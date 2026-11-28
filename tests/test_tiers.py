"""Two price tiers (max_price, exceptional_price) and brand terms in identity matching."""

from datetime import timedelta
from decimal import Decimal

import pytest

from bargain_goblin.config import (
    Config,
    ConfigError,
    Notifications,
    Product,
    Retailer,
    parse_config,
)
from bargain_goblin.identity import check_identity
from bargain_goblin.notify.base import format_event
from bargain_goblin.rules import (
    EventKind,
    ListingHistory,
    Reason,
    SentNotification,
    decide_notification,
    evaluate,
)
from tests.conftest import NOW, make_obs

CFG = Notifications(cooldown_hours=24, notify_on_price_drop_percent=Decimal(10))


def _tiered(config: Config, good: str = "1000", exceptional: str | None = "850") -> Product:
    p = config.product("intel-arc-pro-b65")
    purchase = p.purchase.model_copy(
        update={
            "max_price": Decimal(good),
            "exceptional_price": Decimal(exceptional) if exceptional else None,
        }
    )
    return p.model_copy(update={"purchase": purchase})


def _decide(product: Product, history: ListingHistory, price: str):
    obs = make_obs(price=price)
    decision = evaluate(obs, product, Retailer(), None)
    return decision, decide_notification(obs, decision, history, CFG, NOW)


def _after_deal(price: str) -> ListingHistory:
    return ListingHistory(
        seen_before=True,
        last_qualified=True,
        last_deal=SentNotification(7, EventKind.DEAL, Decimal(price), NOW - timedelta(hours=1)),
        last_notification_id=7,
    )


def test_exceptional_only_when_qualifying_at_or_below_the_tier(config: Config) -> None:
    p = _tiered(config)
    assert evaluate(make_obs(price="850.00"), p, Retailer(), None).exceptional
    assert not evaluate(make_obs(price="850.01"), p, Retailer(), None).exceptional
    # Cheap but not qualifying (out of stock) is never exceptional.
    oos = make_obs(price="500.00", availability="out_of_stock")
    d = evaluate(oos, p, Retailer(), None)
    assert not d.qualifies and not d.exceptional


def test_first_alert_at_exceptional_price_is_marked(config: Config) -> None:
    _, ev = _decide(_tiered(config), ListingHistory(), "800.00")
    assert ev is not None and ev.reason is Reason.FIRST and ev.exceptional


def test_good_then_exceptional_alerts_again(config: Config) -> None:
    """A listing alerted at $949 that drops to $849 (a 10.6% drop, but the point is the tier)."""
    p = _tiered(config)
    _, ev = _decide(p, _after_deal("949.99"), "849.99")
    assert ev is not None and (ev.reason, ev.exceptional) == (Reason.EXCEPTIONAL, True)


def test_small_drop_into_exceptional_still_alerts(config: Config) -> None:
    """$860 -> $850 is only 1.2%, under the price-drop threshold, but crosses the tier."""
    _, ev = _decide(_tiered(config), _after_deal("860.00"), "850.00")
    assert ev is not None and ev.reason is Reason.EXCEPTIONAL


def test_already_exceptional_does_not_realert(config: Config) -> None:
    _, ev = _decide(_tiered(config), _after_deal("840.00"), "835.00")
    assert ev is None


def test_without_a_tier_nothing_changes(config: Config) -> None:
    d, ev = _decide(_tiered(config, exceptional=None), _after_deal("949.99"), "940.00")
    assert not d.exceptional and ev is None


def test_exceptional_message_is_max_priority(config: Config) -> None:
    p = _tiered(config)
    obs = make_obs(price="800.00")
    _, ev = _decide(p, ListingHistory(), "800.00")
    assert ev is not None
    msg = format_event(p, obs, ev, None, "America/Los_Angeles")
    assert msg.title.startswith("EXCEPTIONAL deal: Intel Arc Pro B65 $800.00")
    assert msg.priority == "max"
    assert "target $1,000.00, exceptional $850.00" in msg.body


def test_good_deal_message_unchanged(config: Config) -> None:
    p = _tiered(config)
    obs = make_obs(price="900.00")
    _, ev = _decide(p, ListingHistory(), "900.00")
    assert ev is not None and not ev.exceptional
    msg = format_event(p, obs, ev, None, "America/Los_Angeles")
    assert msg.title.startswith("Deal: ") and msg.priority is None


@pytest.mark.parametrize(
    ("purchase", "error"),
    [
        ("{exceptional_price: 900}", "exceptional_price needs max_price"),
        ("{max_price: 800, exceptional_price: 900}", "is above max_price"),
    ],
)
def test_tier_config_is_checked(purchase: str, error: str) -> None:
    with pytest.raises(ConfigError, match=error):
        parse_config(
            f"products:\n  - id: x\n    name: X\n    manufacturer: Acme\n    purchase: {purchase}\n"
        )


def test_tier_config_accepts_floats_exactly() -> None:
    cfg = parse_config(
        "products:\n  - id: x\n    name: X\n    manufacturer: Acme\n"
        "    purchase: {max_price: 1100, exceptional_price: 849.99}\n"
    )
    assert cfg.products[0].purchase.exceptional_price == Decimal("849.99")


def _gpu(include: list[str], brands: list[str]) -> Product:
    return Product.model_validate(
        {
            "id": "rtx-3090",
            "name": "NVIDIA RTX 3090",
            "manufacturer": "NVIDIA",
            "match": {"include": include, "brand_terms": brands},
        }
    )


@pytest.mark.parametrize(
    ("title", "ok"),
    [
        ("ASUS ROG Strix GeForce RTX 3090 24GB GDDR6X", True),  # no "NVIDIA": the brand term
        ("NVIDIA GeForce RTX 3090 Founders Edition", True),
        ("EVGA RTX 3090 FTW3 Ultra 24GB", False),  # neither NVIDIA nor GeForce
        ("ASUS ROG Strix GeForce RTX 3090 Ti 24GB", True),  # include can't tell Ti apart...
    ],
)
def test_brand_terms_stand_in_for_the_manufacturer(title: str, ok: bool) -> None:
    assert check_identity(_gpu(["RTX 3090"], ["GeForce"]), title, None).verified is ok


def test_excludes_still_win_over_brand_terms() -> None:
    p = _gpu(["RTX 3090"], ["GeForce"]).model_copy()
    p = p.model_copy(update={"match": p.match.model_copy(update={"exclude": [" Ti "]})})
    assert not check_identity(p, "ASUS ROG Strix GeForce RTX 3090 Ti 24GB", None).verified
    assert check_identity(p, "ASUS ROG Strix GeForce RTX 3090 24GB", None).verified
