from datetime import datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from bargain_goblin.models import parse_money
from tests.conftest import make_obs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$1,299.99", "1299.99"),
        ("1299", "1299.00"),
        (" 949.995 ", "950.00"),  # half-up at the cent
        (1000, "1000.00"),
        (Decimal("0.1"), "0.10"),
        ("USD 12.5", "12.50"),
    ],
)
def test_parse_money(raw: object, expected: str) -> None:
    assert parse_money(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", [0.1, True, "", "call for price", "-5", "NaN", None])
def test_parse_money_rejects(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_money(raw)


def test_observation_prices_are_decimal() -> None:
    obs = make_obs(price="1,049.50", shipping_cost="9.99")
    assert obs.price == Decimal("1049.50")
    assert obs.delivered_price == Decimal("1059.49")


def test_delivered_price_unknown_without_shipping_cost() -> None:
    assert make_obs(shipping_cost=None).delivered_price is None


def test_observation_rejects_float_price() -> None:
    with pytest.raises(ValidationError):
        make_obs(price=949.99)


def test_observation_requires_aware_timestamp() -> None:
    with pytest.raises(ValidationError):
        make_obs(observed_at=datetime(2026, 1, 1))


def test_defaults_are_unknown_not_favourable() -> None:
    obs = make_obs(availability="unknown")
    minimal = obs.model_validate(
        {"product_id": "p", "retailer": "newegg", "url": "u", "title": "t", "strategy": "html"}
    )
    assert minimal.availability == "unknown"
    assert minimal.shipping == "unknown"
    assert minimal.pickup == "unknown"
    assert minimal.identity_verified is False
    assert minimal.is_marketplace is None
