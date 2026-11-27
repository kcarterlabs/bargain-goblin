"""Run Alembic programmatically, so the container needs no alembic.ini."""

from __future__ import annotations

import re

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, text


def alembic_config() -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", "bargain_goblin:migrations")
    return cfg


def upgrade(engine: Engine, revision: str = "head") -> None:
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, revision)


def current(engine: Engine) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


_ROLE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def grant_reader(engine: Engine, role: str) -> bool:
    """Give a read-only role (the homelab's `grafanareader`, created by CloudNativePG) SELECT on
    every table, now and in future migrations. Idempotent; run at startup after `upgrade`.
    False, and nothing granted, if the role doesn't exist (yet): the next start grants it."""
    if not _ROLE.match(role):
        raise ValueError(f"not a plain role name: {role!r}")
    with engine.begin() as conn:
        if (
            conn.execute(text("select 1 from pg_roles where rolname = :r"), {"r": role}).first()
            is None
        ):
            return False
        q = conn.dialect.identifier_preparer.quote
        r = q(role)
        db = q(conn.execute(text("select current_database()")).scalar_one())
        for stmt in (
            f"grant connect on database {db} to {r}",
            f"grant usage on schema public to {r}",
            f"grant select on all tables in schema public to {r}",
            # Tables a later migration creates (as this role, the database's owner).
            f"alter default privileges in schema public grant select on tables to {r}",
        ):
            conn.execute(text(stmt))
    return True
