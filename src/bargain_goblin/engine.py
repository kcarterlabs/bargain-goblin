"""Run pipeline: fetch (async, per-retailer isolated) -> identity -> persist -> rules ->
dedup -> notify. Shared by the one-shot CLI commands and `serve`."""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from bargain_goblin import metrics
from bargain_goblin.adapters.base import (
    REGISTRY,
    RUNNABLE,
    AdapterUnavailable,
    RetailerAdapter,
    ScrapeError,
    support_levels,
)
from bargain_goblin.config import Config, Product
from bargain_goblin.db import repo
from bargain_goblin.db.schema import ExecutionStatus
from bargain_goblin.db.session import LockHeld, run_lock
from bargain_goblin.identity import check_identity
from bargain_goblin.models import ErrorKind, Observation, ScrapeFailure, utcnow
from bargain_goblin.notify.base import Deliverer, Notifier, format_event
from bargain_goblin.rules import decide_notification, evaluate

log = logging.getLogger(__name__)


class ExitCode(enum.IntEnum):
    OK = 0
    PARTIAL = 1
    FAILED = 2
    CONFIG = 3
    LOCKED = 4
    DATABASE = 5


class Job(enum.StrEnum):
    CHECK = "check"
    DISCOVER = "discover"
    PRUNE = "prune"


@dataclass
class Runtime:
    config: Config
    db: Engine
    adapters: dict[str, RetailerAdapter]
    skipped: dict[str, str]
    notifier: Notifier | None
    deliverer: Deliverer = field(default_factory=Deliverer)
    clock: Callable[[], datetime] = utcnow


def build_adapters(
    config: Config, client: httpx.AsyncClient
) -> tuple[dict[str, RetailerAdapter], dict[str, str]]:
    """Instantiate adapters for enabled retailers that can run; explain the rest."""
    adapters: dict[str, RetailerAdapter] = {}
    skipped: dict[str, str] = {}
    for name in config.enabled_retailers():
        entry = REGISTRY[name]
        if entry.factory is None or entry.support not in RUNNABLE:
            skipped[name] = f"{entry.support}: {entry.note}"
            continue
        try:
            adapters[name] = entry.factory(config, client)
        except AdapterUnavailable as exc:
            skipped[name] = f"unavailable: {exc}"
    return adapters, skipped


@dataclass
class RetailerOutcome:
    observations: list[Observation] = field(default_factory=list)
    failures: list[ScrapeFailure] = field(default_factory=list)
    identity_rejected: int = 0
    calls: int = 0  # fetch/discover calls made, whatever they returned

    @property
    def status(self) -> str:
        if self.failures and not self.observations:
            return "failed"
        if self.failures:
            return "partial"
        return "ok"


async def _sequential(
    retailer: str,
    calls: Iterable[tuple[str | None, str | None, Any]],
    sem: asyncio.Semaphore,
) -> RetailerOutcome:
    """Run one retailer's calls sequentially, each holding the global concurrency semaphore.
    Spacing between requests is the adapter's PoliteFetcher's job. Every exception becomes
    a classified failure."""
    out = RetailerOutcome()
    for url, product_id, make_call in calls:
        out.calls += 1
        try:
            async with sem:
                result = await make_call()
        except ScrapeError as exc:
            out.failures.append(
                ScrapeFailure(
                    retailer=retailer,
                    url=url,
                    product_id=product_id,
                    kind=exc.kind,
                    detail=exc.detail,
                )
            )
            metrics.SCRAPES.labels(retailer, "error").inc()
            metrics.SCRAPE_ERRORS.labels(retailer, str(exc.kind)).inc()
            continue
        except Exception as exc:  # isolate adapter bugs to this retailer
            log.exception("adapter crashed", extra={"retailer": retailer, "product": product_id})
            out.failures.append(
                ScrapeFailure(
                    retailer=retailer,
                    url=url,
                    product_id=product_id,
                    kind=ErrorKind.PARSER,
                    detail=f"unexpected {type(exc).__name__}",
                )
            )
            metrics.SCRAPES.labels(retailer, "error").inc()
            metrics.SCRAPE_ERRORS.labels(retailer, str(ErrorKind.PARSER)).inc()
            continue
        found = result if isinstance(result, list) else [result]
        out.observations.extend(found)
        metrics.SCRAPES.labels(retailer, "ok").inc()
        metrics.LAST_SUCCESS.labels(retailer).set(time.time())
    return out


def _check_calls(
    rt: Runtime, retailer: str, adapter: RetailerAdapter, products: list[Product]
) -> list[tuple[str | None, str | None, Any]]:
    calls: list[tuple[str | None, str | None, Any]] = []
    with Session(rt.db) as s:
        for product in products:
            # Known listings first (their stored URL is canonical), then configured URLs;
            # one fetch per retailer item even if spelled differently.
            by_item: dict[str, str] = {}
            configured = [str(u) for u in product.urls if adapter.handles(str(u))]
            for url in [*repo.known_listing_urls(s, product.id, retailer), *configured]:
                by_item.setdefault(adapter.item_key(url), url)
            for url in by_item.values():
                calls.append((url, product.id, lambda u=url, p=product: adapter.fetch(u, p)))
    return calls


def _discover_calls(
    adapter: RetailerAdapter, products: list[Product]
) -> list[tuple[str | None, str | None, Any]]:
    if not adapter.can_discover:
        return []
    return [(None, p.id, lambda p=p: adapter.discover(p)) for p in products]


async def _fetch(
    rt: Runtime, job: Job, products: list[Product], retailers: list[str]
) -> dict[str, RetailerOutcome]:
    sem = asyncio.Semaphore(rt.config.settings.max_concurrent_requests)
    names = [r for r in retailers if r in rt.adapters]
    tasks = []
    for name in names:
        adapter = rt.adapters[name]
        calls = (
            _check_calls(rt, name, adapter, products)
            if job is Job.CHECK
            else _discover_calls(adapter, products)
        )
        tasks.append(_sequential(name, calls, sem))
    results = await asyncio.gather(*tasks)
    return dict(zip(names, results, strict=True))


async def _process(
    rt: Runtime, job: Job, execution_id: Any, outcomes: dict[str, RetailerOutcome]
) -> dict[str, int]:
    counts = {"observations": 0, "qualifying": 0, "notified": 0, "notify_failed": 0}
    cfg = rt.config
    for retailer, outcome in outcomes.items():
        retailer_cfg = cfg.retailers[retailer]
        for raw in outcome.observations:
            product = cfg.product(raw.product_id)
            ident = check_identity(product, raw.title, raw.mpn)
            obs = raw.model_copy(update={"identity_verified": ident.verified})
            if not ident.verified:
                outcome.identity_rejected += 1
                if job is Job.DISCOVER:
                    continue  # don't store unrelated search results as listings
                log.warning(
                    "identity mismatch",
                    extra={"retailer": retailer, "product": product.id, "reason": ident.reason},
                )
            if job is Job.DISCOVER:
                metrics.LISTINGS_DISCOVERED.labels(retailer).inc()

            with Session(rt.db) as s, s.begin():
                listing_id = repo.upsert_listing(s, obs)
                prev = repo.previous_price(s, listing_id, obs.observed_at)
                history = repo.listing_history(s, listing_id, obs.observed_at)
                decision = evaluate(obs, product, retailer_cfg, prev)
                obs_id = repo.record_observation(s, listing_id, obs, decision, execution_id)
                event = decide_notification(obs, decision, history, cfg.notifications, rt.clock())
                claimed = None
                if event is not None and rt.notifier is not None:
                    claimed = repo.claim_notification(s, listing_id, obs_id, event, obs.price)
            counts["observations"] += 1
            counts["qualifying"] += int(decision.qualifies)
            if event is not None and rt.notifier is None:
                log.warning(
                    "notification due but no notifier configured",
                    extra={"product": product.id, "retailer": retailer},
                )
            if event is None or claimed is None or rt.notifier is None:
                continue

            message = format_event(product, obs, event, prev, cfg.settings.timezone)
            result = await rt.deliverer.deliver(rt.notifier, message)
            with Session(rt.db) as s, s.begin():
                repo.finish_notification(
                    s,
                    claimed,
                    sent=result.sent,
                    attempts=result.attempts,
                    error=result.error,
                    at=rt.clock(),
                )
            metrics.NOTIFICATIONS.labels(str(event.kind), "sent" if result.sent else "failed").inc()
            counts["notified" if result.sent else "notify_failed"] += 1
            log.info(
                "notification",
                extra={
                    "product": product.id,
                    "retailer": retailer,
                    "kind": str(event.kind),
                    "reason": str(event.reason),
                    "sent": result.sent,
                    "attempts": result.attempts,
                },
            )
    return counts


def _exit_code(outcomes: dict[str, RetailerOutcome], ran_anything: bool) -> ExitCode:
    if not ran_anything:
        return ExitCode.FAILED
    statuses = [o.status for o in outcomes.values()]
    if statuses and all(s == "failed" for s in statuses):
        return ExitCode.FAILED
    if any(s != "ok" for s in statuses):
        return ExitCode.PARTIAL
    return ExitCode.OK


async def run_scrape_job(
    rt: Runtime,
    job: Job,
    product_ids: list[str] | None = None,
    retailers: list[str] | None = None,
) -> tuple[dict[str, Any], ExitCode]:
    products = [p for p in rt.config.products if not product_ids or p.id in product_ids]
    wanted = [r for r in rt.config.enabled_retailers() if not retailers or r in retailers]
    started = time.monotonic()
    try:
        with run_lock(rt.db, str(job)):
            with Session(rt.db) as s, s.begin():
                repo.sync_config(s, rt.config, support_levels())
                ex = repo.start_execution(s, str(job), rt.clock())
            log.info("run started", extra={"job": str(job), "execution_id": str(ex.id)})

            for name in rt.config.enabled_retailers():
                metrics.RETAILER_SKIPPED.labels(name).set(1 if name in rt.skipped else 0)

            outcomes = await _fetch(rt, job, products, wanted)
            counts = await _process(rt, job, ex.id, outcomes)
            # "Nothing ran" means no runnable adapter for this selection. An adapter that made its
            # calls and found nothing (discover: no matching listings) or had none to make (check
            # before the first discover) ran fine: that's not a failure to alert on.
            ran = bool(outcomes)
            code = _exit_code(outcomes, ran)
            summary: dict[str, Any] = {
                "execution_id": str(ex.id),
                "job": str(job),
                "started_at": ex.started_at.isoformat(),
                "exit_code": int(code),
                "products": [p.id for p in products],
                "retailers": {
                    name: {
                        "status": o.status,
                        "observations": len(o.observations),
                        "identity_rejected": o.identity_rejected,
                        "failures": [
                            {
                                "kind": str(f.kind),
                                "detail": f.detail,
                                "url": f.url,
                                "product": f.product_id,
                            }
                            for f in o.failures
                        ],
                    }
                    for name, o in outcomes.items()
                },
                "skipped_retailers": {k: v for k, v in rt.skipped.items() if k in wanted},
                **counts,
            }
            if not ran:
                summary["note"] = "nothing ran: no runnable adapter for this selection"
            elif not any(o.calls for o in outcomes.values()):
                summary["note"] = (
                    "no listings to check yet: discover hasn't found any and no urls are configured"
                    if job is Job.CHECK
                    else "no adapter can discover for this selection"
                )
            elif not counts["observations"] and not any(o.failures for o in outcomes.values()):
                summary["note"] = "no matching listings found"
            status = {
                ExitCode.OK: ExecutionStatus.SUCCESS,
                ExitCode.PARTIAL: ExecutionStatus.PARTIAL,
            }.get(code, ExecutionStatus.FAILED)
            with Session(rt.db) as s, s.begin():
                repo.finish_execution(s, ex.id, status, summary, rt.clock())
    except LockHeld:
        return {
            "job": str(job),
            "exit_code": int(ExitCode.LOCKED),
            "note": "another run of this job holds the lock",
        }, ExitCode.LOCKED

    if job is Job.CHECK:
        metrics.QUALIFYING.set(counts["qualifying"])
    metrics.RUNS.labels(str(job), status).inc()
    metrics.RUN_DURATION.labels(str(job)).observe(time.monotonic() - started)
    if code in (ExitCode.OK, ExitCode.PARTIAL):
        metrics.LAST_RUN_SUCCESS.labels(str(job)).set(time.time())
    log.info(
        "run finished", extra={"job": str(job), "execution_id": str(ex.id), "exit_code": int(code)}
    )
    return summary, code


def run_prune(rt: Runtime) -> tuple[dict[str, Any], ExitCode]:
    try:
        with run_lock(rt.db, str(Job.PRUNE)), Session(rt.db) as s, s.begin():
            result = repo.prune(s, rt.config.retention, rt.clock())
    except LockHeld:
        return {"job": "prune", "exit_code": int(ExitCode.LOCKED)}, ExitCode.LOCKED
    metrics.RUNS.labels("prune", "success").inc()
    metrics.LAST_RUN_SUCCESS.labels("prune").set(time.time())
    return {
        "job": "prune",
        "exit_code": 0,
        "deleted_observations": result.observations,
        "deleted_executions": result.executions,
    }, ExitCode.OK
