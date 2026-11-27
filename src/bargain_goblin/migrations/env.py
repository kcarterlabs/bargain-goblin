"""Alembic environment. The URL comes from DATABASE_URL / PG* env vars, never alembic.ini."""

from __future__ import annotations

from alembic import context
from sqlalchemy import Connection

from bargain_goblin.db.schema import Base
from bargain_goblin.db.session import database_url, make_engine

target_metadata = Base.metadata


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        # Serialize concurrent `migrate` calls (e.g. two pods starting at once).
        context.execute("SELECT pg_advisory_xact_lock(hashtext('bargain-goblin:migrate'))")
        context.run_migrations()


def run_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    engine = make_engine(database_url())
    with engine.connect() as conn:
        _run(conn)
    engine.dispose()


if context.is_offline_mode():
    raise SystemExit("offline migrations are not supported")
run_online()
