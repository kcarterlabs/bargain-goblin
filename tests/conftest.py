from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text

from bargain_goblin.config import Config, parse_config
from bargain_goblin.models import (
    Availability,
    Condition,
    ExtractionStrategy,
    Observation,
    Shipping,
)

ROOT = Path(__file__).resolve().parent.parent
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://bargain_goblin:dev-only-password@127.0.0.1:55432/bargain_goblin",
)
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


@pytest.fixture
def config() -> Config:
    text_ = (ROOT / "config.example.yaml").read_text()
    return parse_config(text_, {"NTFY_URL": "https://ntfy.example/deals-test"})


def make_obs(**overrides: Any) -> Observation:
    base: dict[str, Any] = {
        "product_id": "intel-arc-pro-b65",
        "retailer": "newegg",
        "url": "https://www.newegg.com/p/N82E1",
        "title": "Intel Arc Pro B65 32GB GDDR6 Workstation Graphics Card",
        "manufacturer": "Intel",
        "seller": "Newegg",
        "is_marketplace": False,
        "condition": Condition.NEW,
        "price": Decimal("949.99"),
        "shipping_cost": Decimal("0.00"),
        "availability": Availability.IN_STOCK,
        "shipping": Shipping.AVAILABLE,
        "pickup": Shipping.UNAVAILABLE,
        "identity_verified": True,
        "observed_at": NOW,
        "strategy": ExtractionStrategy.JSON_LD,
    }
    base.update(overrides)
    return Observation(**base)


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    from sqlalchemy.engine import make_url

    from bargain_goblin.db import migrate
    from bargain_goblin.db.session import make_engine

    engine = make_engine(make_url(TEST_DB_URL))
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - environment dependent
        engine.dispose()
        pytest.skip(f"test database unreachable ({type(exc).__name__}); run `make db-up`")
    migrate.upgrade(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db(db_engine: Engine) -> Engine:
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE notifications, price_observations, listings, scrape_executions,"
                " products, retailers RESTART IDENTITY CASCADE"
            )
        )
    return db_engine
