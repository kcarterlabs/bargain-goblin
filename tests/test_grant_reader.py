import pytest
from sqlalchemy import Engine, text

from bargain_goblin.db.migrate import grant_reader

ROLE = "bgtestreader"


@pytest.fixture
def reader(db_engine: Engine):  # type: ignore[no-untyped-def]
    with db_engine.begin() as conn:
        conn.execute(text(f"drop owned by {ROLE}") if _exists(conn) else text("select 1"))
        conn.execute(text(f"drop role if exists {ROLE}"))
        conn.execute(text(f"create role {ROLE} login"))
    yield ROLE
    with db_engine.begin() as conn:
        conn.execute(text(f"drop owned by {ROLE}"))
        conn.execute(text(f"drop role {ROLE}"))


def _exists(conn) -> bool:  # type: ignore[no-untyped-def]
    return (
        conn.execute(text("select 1 from pg_roles where rolname = :r"), {"r": ROLE}).first()
        is not None
    )


def _can_select(engine: Engine, table: str) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text("select has_table_privilege(:r, :t, 'select')"), {"r": ROLE, "t": table}
            ).scalar_one()
        )


def test_grants_select_on_existing_and_future_tables(db_engine: Engine, reader: str) -> None:
    assert not _can_select(db_engine, "price_observations")
    assert grant_reader(db_engine, reader) is True
    assert grant_reader(db_engine, reader) is True  # idempotent
    assert _can_select(db_engine, "price_observations")
    assert _can_select(db_engine, "notifications")
    with db_engine.begin() as conn:
        conn.execute(text("create table later_migration (x int)"))
    try:
        assert _can_select(db_engine, "later_migration")
    finally:
        with db_engine.begin() as conn:
            conn.execute(text("drop table later_migration"))


def test_only_select(db_engine: Engine, reader: str) -> None:
    grant_reader(db_engine, reader)
    with db_engine.connect() as conn:
        for priv in ("insert", "update", "delete"):
            assert not conn.execute(
                text("select has_table_privilege(:r, 'listings', :p)"), {"r": ROLE, "p": priv}
            ).scalar_one()


def test_missing_role_grants_nothing(db_engine: Engine) -> None:
    assert grant_reader(db_engine, "nosuchrole") is False


def test_rejects_anything_but_a_plain_name(db_engine: Engine) -> None:
    with pytest.raises(ValueError):
        grant_reader(db_engine, 'x"; drop table listings; --')
