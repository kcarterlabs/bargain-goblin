"""bargain-goblin command line. One-shot commands print a JSON summary to stdout and exit
with an engine.ExitCode; `serve` runs the schedules and serves /metrics."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, NoReturn

import click
import httpx
from prometheus_client import start_http_server
from sqlalchemy.exc import OperationalError

from bargain_goblin import __version__, logs, metrics
from bargain_goblin.adapters.base import REGISTRY
from bargain_goblin.config import KNOWN_RETAILERS, Config, ConfigError, load_config
from bargain_goblin.db import migrate as db_migrate
from bargain_goblin.db.session import DatabaseConfigError, make_engine, safe_url
from bargain_goblin.engine import ExitCode, Job, Runtime, build_adapters, run_prune, run_scrape_job
from bargain_goblin.notify.base import Deliverer, Message, Notifier
from bargain_goblin.notify.ntfy import NtfyNotifier

log = logging.getLogger("bargain_goblin")


def _emit(summary: dict[str, Any]) -> None:
    click.echo(json.dumps(summary, indent=2, default=str))


def _exit(code: ExitCode) -> NoReturn:
    sys.exit(int(code))


def _load(ctx: click.Context) -> Config:
    path: Path = ctx.obj["config_path"]
    try:
        return load_config(path)
    except ConfigError as exc:
        click.echo(f"error: {exc}", err=True)
        _exit(ExitCode.CONFIG)


def _db_errors[T](fn: Callable[[], T]) -> T:
    try:
        return fn()
    except DatabaseConfigError as exc:
        click.echo(f"error: {exc}", err=True)
        _exit(ExitCode.DATABASE)
    except OperationalError as exc:
        click.echo(f"error: database unavailable: {exc.orig}", err=True)
        _exit(ExitCode.DATABASE)


def _http_client(config: Config) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=config.settings.request_timeout_seconds,
        headers={"User-Agent": config.settings.user_agent},
        follow_redirects=True,
    )


def _notifier(config: Config, client: httpx.AsyncClient) -> Notifier | None:
    ntfy = config.notifications.ntfy
    return NtfyNotifier(ntfy, client) if ntfy is not None else None


@asynccontextmanager
async def _runtime(config: Config) -> AsyncIterator[Runtime]:
    engine = make_engine()
    async with _http_client(config) as client:
        adapters, skipped = build_adapters(config, client)
        for name, why in skipped.items():
            log.warning("retailer skipped", extra={"retailer": name, "reason": why})
        try:
            yield Runtime(
                config=config,
                db=engine,
                adapters=adapters,
                skipped=skipped,
                notifier=_notifier(config, client),
                deliverer=Deliverer(max_attempts=config.notifications.max_attempts),
            )
        finally:
            engine.dispose()


def _validate_selection(
    config: Config, products: tuple[str, ...], retailers: tuple[str, ...]
) -> None:
    ids = {p.id for p in config.products}
    bad = [p for p in products if p not in ids]
    if bad:
        click.echo(f"error: unknown product(s) {bad}; configured: {sorted(ids)}", err=True)
        _exit(ExitCode.CONFIG)
    enabled = set(config.enabled_retailers())
    bad = [r for r in retailers if r not in enabled]
    if bad:
        click.echo(f"error: retailer(s) {bad} not enabled; enabled: {sorted(enabled)}", err=True)
        _exit(ExitCode.CONFIG)


@click.group()
@click.version_option(__version__)
@click.option(
    "--config",
    "config_path",
    envvar="BARGAIN_GOBLIN_CONFIG",
    default="config.yaml",
    show_default=True,
    type=click.Path(path_type=Path),
    help="YAML config file.",
)
@click.option("--log-level", envvar="LOG_LEVEL", default="INFO", show_default=True)
@click.option(
    "--log-format",
    envvar="LOG_FORMAT",
    type=click.Choice(["json", "text"]),
    default="json",
    show_default=True,
)
@click.pass_context
def main(ctx: click.Context, config_path: Path, log_level: str, log_format: str) -> None:
    """Self-hosted hardware price monitor."""
    logs.setup(log_level, json_output=log_format == "json")
    ctx.obj = {"config_path": config_path}


@main.command("validate-config")
@click.pass_context
def validate_config(ctx: click.Context) -> None:
    """Load and validate the config; list products and retailer support."""
    config = _load(ctx)
    _emit(
        {
            "valid": True,
            "products": [p.id for p in config.products],
            "retailers": {
                name: {
                    "enabled": name in config.enabled_retailers(),
                    "support": str(REGISTRY[name].support),
                    "note": REGISTRY[name].note,
                }
                for name in KNOWN_RETAILERS
            },
            "ntfy_configured": config.notifications.ntfy is not None,
        }
    )


@main.command()
def migrate() -> None:
    """Apply database migrations (safe to run concurrently and repeatedly)."""

    def go() -> dict[str, Any]:
        engine = make_engine()
        try:
            before = db_migrate.current(engine)
            db_migrate.upgrade(engine)
            after = db_migrate.current(engine)
        finally:
            engine.dispose()
        return {"database": safe_url(engine.url), "before": before, "after": after}

    _emit(_db_errors(go))


def _scrape(
    ctx: click.Context, job: Job, products: tuple[str, ...], retailers: tuple[str, ...]
) -> None:
    config = _load(ctx)
    _validate_selection(config, products, retailers)

    async def go() -> tuple[dict[str, Any], ExitCode]:
        async with _runtime(config) as rt:
            return await run_scrape_job(rt, job, list(products) or None, list(retailers) or None)

    summary, code = _db_errors(lambda: asyncio.run(go()))
    _emit(summary)
    _exit(code)


_product_opt = click.option("--product", "products", multiple=True, help="Only this product id.")
_retailer_opt = click.option("--retailer", "retailers", multiple=True, help="Only this retailer.")


@main.command()
@_product_opt
@_retailer_opt
@click.pass_context
def check(ctx: click.Context, products: tuple[str, ...], retailers: tuple[str, ...]) -> None:
    """Check configured and previously discovered product pages once."""
    _scrape(ctx, Job.CHECK, products, retailers)


@main.command()
@_product_opt
@_retailer_opt
@click.pass_context
def discover(ctx: click.Context, products: tuple[str, ...], retailers: tuple[str, ...]) -> None:
    """Search retailer catalogs for new listings once."""
    _scrape(ctx, Job.DISCOVER, products, retailers)


@main.command()
@click.pass_context
def prune(ctx: click.Context) -> None:
    """Delete observations and execution logs past their retention."""
    config = _load(ctx)

    async def go() -> tuple[dict[str, Any], ExitCode]:
        async with _runtime(config) as rt:
            return run_prune(rt)

    summary, code = _db_errors(lambda: asyncio.run(go()))
    _emit(summary)
    _exit(code)


@main.command("test-notification")
@click.pass_context
def test_notification(ctx: click.Context) -> None:
    """Send a test message to the configured ntfy topic (a real notification)."""
    config = _load(ctx)
    if config.notifications.ntfy is None:
        click.echo("error: notifications.ntfy is not configured", err=True)
        _exit(ExitCode.CONFIG)

    async def go() -> dict[str, Any]:
        async with _http_client(config) as client:
            notifier = _notifier(config, client)
            assert notifier is not None
            result = await Deliverer(max_attempts=config.notifications.max_attempts).deliver(
                notifier,
                Message(
                    title="bargain-goblin test",
                    body="Test notification from bargain-goblin.",
                    tags=("test_tube",),
                    priority="default",
                ),
            )
        return {"sent": result.sent, "attempts": result.attempts, "error": result.error}

    summary = asyncio.run(go())
    _emit(summary)
    _exit(ExitCode.OK if summary["sent"] else ExitCode.FAILED)


@main.command()
@click.option("--metrics-port", envvar="METRICS_PORT", default=9108, show_default=True, type=int)
@click.option(
    "--migrate/--no-migrate",
    "run_migrations",
    default=True,
    show_default=True,
    help="Apply migrations before starting.",
)
@click.pass_context
def serve(ctx: click.Context, metrics_port: int, run_migrations: bool) -> None:
    """Run the configured schedules forever and serve Prometheus metrics."""
    from bargain_goblin import scheduler
    from bargain_goblin.models import utcnow

    config = _load(ctx)
    if run_migrations:

        def mig() -> None:
            engine = make_engine()
            try:
                db_migrate.upgrade(engine)
            finally:
                engine.dispose()

        _db_errors(mig)
    reader = os.environ.get("BARGAIN_GOBLIN_READER_ROLE", "").strip()
    if reader:

        def grant() -> None:
            engine = make_engine()
            try:
                if db_migrate.grant_reader(engine, reader):
                    log.info("read access granted", extra={"role": reader})
                else:
                    log.warning(
                        "reader role doesn't exist yet; restart to grant it", extra={"role": reader}
                    )
            finally:
                engine.dispose()

        _db_errors(grant)
    metrics.init_series(config.enabled_retailers())
    start_http_server(metrics_port)
    log.info("metrics listening", extra={"port": metrics_port})

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        async with _runtime(config) as rt:

            async def check_job() -> object:
                return (await run_scrape_job(rt, Job.CHECK))[0]

            async def discover_job() -> object:
                return (await run_scrape_job(rt, Job.DISCOVER))[0]

            async def prune_job() -> object:
                return (await asyncio.to_thread(run_prune, rt))[0]

            await scheduler.run_forever(
                config.schedules,
                config.settings.timezone,
                {"check": check_job, "discover": discover_job, "prune": prune_job},
                stop,
                utcnow,
            )

    _db_errors(lambda: asyncio.run(go()))
