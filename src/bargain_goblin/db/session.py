"""Engine creation and the cross-process run lock."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL, make_url


class DatabaseConfigError(Exception):
    pass


def database_url(env: dict[str, str] | None = None) -> URL:
    """DATABASE_URL, or PGHOST/PGUSER/PGPASSWORD/PGDATABASE[/PGPORT] (the K3s Secret path)."""
    env = dict(os.environ) if env is None else env
    if url := env.get("DATABASE_URL"):
        parsed = make_url(url)
        if parsed.drivername in ("postgresql", "postgres"):
            parsed = parsed.set(drivername="postgresql+psycopg")
        return parsed
    missing = [k for k in ("PGHOST", "PGUSER", "PGPASSWORD", "PGDATABASE") if not env.get(k)]
    if missing:
        raise DatabaseConfigError(
            "set DATABASE_URL, or all of PGHOST, PGUSER, PGPASSWORD, PGDATABASE "
            f"(missing: {', '.join(missing)})"
        )
    return URL.create(
        "postgresql+psycopg",
        username=env["PGUSER"],
        password=env["PGPASSWORD"],
        host=env["PGHOST"],
        port=int(env.get("PGPORT", "5432")),
        database=env["PGDATABASE"],
        query={"sslmode": env["PGSSLMODE"]} if env.get("PGSSLMODE") else {},
    )


def safe_url(url: URL) -> str:
    """URL for logs, with the password hidden."""
    return url.render_as_string(hide_password=True)


def make_engine(url: URL | None = None) -> Engine:
    return create_engine(
        url or database_url(),
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=2,
        connect_args={"connect_timeout": 10, "application_name": "bargain-goblin"},
    )


class LockHeld(Exception):
    """Another run of the same job holds the lock."""


@contextmanager
def run_lock(engine: Engine, job: str) -> Iterator[None]:
    """Session-level Postgres advisory lock, so check/discover/prune never overlap,
    whether started by `serve`, by hand or by an external scheduler."""
    with engine.connect() as conn:
        got = conn.execute(
            text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": f"bargain-goblin:{job}"}
        ).scalar_one()
        conn.commit()
        if not got:
            raise LockHeld(job)
        try:
            yield
        finally:
            conn.execute(
                text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": f"bargain-goblin:{job}"}
            )
            conn.commit()
