from datetime import timedelta
from decimal import Decimal

import pytest

from bargain_goblin.config import Config, Notifications, Retailer
from bargain_goblin.models import Availability, Condition, ExtractionStatus, Shipping
from bargain_goblin.rules import (
    EventKind,
    ListingHistory,
    Reason,
    SentNotification,
    decide_notification,
    evaluate,
)
from tests.conftest import NOW, make_obs

STRICT = Retailer()  # marketplace and pickup-only excluded


def _eval(config: Config, prev: Decimal | None = None, rcfg: Retailer = STRICT, **kw):
    return evaluate(make_obs(**kw), config.product("intel-arc-pro-b65"), rcfg, prev)


def test_qualifying_listing(config: Config) -> None:
    d = _eval(config)
    assert d.qualifies, d.failures


def test_price_at_target_qualifies_above_does_not(config: Config) -> None:
    assert _eval(config, price="1000.00").qualifies
    d = _eval(config, price="1000.01")
    assert not d.qualifies
    assert "above max" in d.failures[0]


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("availability", Availability.UNKNOWN, "availability is unknown"),
        ("availability", Availability.OUT_OF_STOCK, "availability is out_of_stock"),
        ("availability", Availability.PREORDER, "availability is preorder"),
        ("shipping", Shipping.UNKNOWN, "shipping is unknown"),
        ("identity_verified", False, "identity not verified"),
        ("is_marketplace", None, "marketplace status unknown"),
        ("is_marketplace", True, "marketplace seller"),
        ("condition", Condition.UNKNOWN, "condition unknown"),
        ("condition", Condition.REFURBISHED, "condition refurbished"),
        ("price", None, "price unknown"),
        ("status", ExtractionStatus.FAILED, "extraction failed"),
    ],
)
def test_unknown_or_bad_values_never_qualify(
    config: Config, field: str, value: object, fragment: str
) -> None:
    d = _eval(config, **{field: value})
    assert not d.qualifies
    assert any(fragment in f for f in d.failures), d.failures


def test_pickup_only_does_not_qualify_when_shipping_required(config: Config) -> None:
    d = _eval(
        config, retailer="microcenter", shipping=Shipping.UNAVAILABLE, pickup=Shipping.AVAILABLE
    )
    assert not d.qualifies
    assert "shipping is unavailable" in d.failures
    assert "may be pickup-only" in d.failures


def test_pickup_only_excluded_even_without_shipping_requirement(config: Config) -> None:
    product = config.product("intel-arc-pro-b65")
    product = product.model_copy(
        update={"purchase": product.purchase.model_copy(update={"require_shipping": False})}
    )
    obs = make_obs(shipping=Shipping.UNAVAILABLE, pickup=Shipping.AVAILABLE)
    assert not evaluate(obs, product, STRICT, None).qualifies
    assert evaluate(obs, product, Retailer(allow_pickup_only=True), None).qualifies


def test_marketplace_allowed_when_configured(config: Config) -> None:
    assert _eval(config, rcfg=Retailer(allow_marketplace=True), is_marketplace=True).qualifies


def test_delivered_price_limit_needs_known_shipping_cost(config: Config) -> None:
    product = config.product("intel-arc-pro-b65")
    capped = product.model_copy(
        update={
            "purchase": product.purchase.model_copy(
                update={"max_delivered_price": Decimal("960.00")}
            )
        }
    )
    assert evaluate(make_obs(shipping_cost="9.99"), capped, STRICT, None).qualifies
    assert not evaluate(make_obs(shipping_cost="10.02"), capped, STRICT, None).qualifies
    unknown = evaluate(make_obs(shipping_cost=None), capped, STRICT, None)
    assert "delivered price unknown" in unknown.failures


def test_min_drop_percent(config: Config) -> None:
    product = config.product("intel-arc-pro-b65")
    p = product.model_copy(
        update={"purchase": product.purchase.model_copy(update={"min_drop_percent": Decimal(10)})}
    )
    assert evaluate(make_obs(price="900.00"), p, STRICT, Decimal("1000.00")).qualifies
    assert not evaluate(make_obs(price="900.01"), p, STRICT, Decimal("1000.00")).qualifies
    assert not evaluate(make_obs(price="500.00"), p, STRICT, None).qualifies


def test_retailer_and_seller_allowlists(config: Config) -> None:
    product = config.product("intel-arc-pro-b65")
    p = product.model_copy(
        update={
            "purchase": product.purchase.model_copy(
                update={"retailers": ["bhphoto"], "sellers": ["newegg"]}
            )
        }
    )
    d = evaluate(make_obs(), p, STRICT, None)
    assert "retailer newegg not in allowlist" in d.failures
    p2 = p.model_copy(update={"purchase": p.purchase.model_copy(update={"retailers": None})})
    assert evaluate(make_obs(seller="NEWEGG"), p2, STRICT, None).qualifies
    assert "seller unknown" in evaluate(make_obs(seller=None), p2, STRICT, None).failures


# --- notification decisions ------------------------------------------------------------

CFG = Notifications(cooldown_hours=24, notify_on_price_drop_percent=Decimal(10))


def _sent(price: str, hours_ago: float, id_: int = 7) -> SentNotification:
    return SentNotification(
        id=id_, kind=EventKind.DEAL, price=Decimal(price), sent_at=NOW - timedelta(hours=hours_ago)
    )


def _decide(config: Config, history: ListingHistory, cfg: Notifications = CFG, **kw):
    obs = make_obs(**kw)
    decision = evaluate(obs, config.product("intel-arc-pro-b65"), STRICT, None)
    return decide_notification(obs, decision, history, cfg, NOW)


def test_first_qualifying_notifies(config: Config) -> None:
    ev = _decide(config, ListingHistory())
    assert ev is not None
    assert (ev.kind, ev.reason) == (EventKind.DEAL, Reason.FIRST)


def test_unchanged_listing_does_not_renotify(config: Config) -> None:
    h = ListingHistory(
        seen_before=True,
        last_availability=Availability.IN_STOCK,
        last_qualified=True,
        last_deal=_sent("949.99", 2),
        last_notification_id=7,
    )
    assert _decide(config, h) is None


def test_price_drop_renotifies_only_past_threshold(config: Config) -> None:
    h = ListingHistory(
        seen_before=True, last_qualified=True, last_deal=_sent("999.00", 1), last_notification_id=7
    )
    assert _decide(config, h, price="900.00") is None  # 9.9%
    ev = _decide(config, h, price="899.10")  # exactly 10%
    assert ev is not None
    assert ev.reason is Reason.PRICE_DROP


def test_back_in_stock_renotifies(config: Config) -> None:
    h = ListingHistory(
        seen_before=True,
        last_availability=Availability.OUT_OF_STOCK,
        last_qualified=False,
        went_out_of_stock_since_last_deal=True,
        last_deal=_sent("949.99", 3),
        last_notification_id=7,
    )
    ev = _decide(config, h)
    assert ev is not None
    assert ev.reason is Reason.BACK_IN_STOCK  # more specific than newly-eligible
    h2 = ListingHistory(
        seen_before=True,
        last_qualified=True,
        went_out_of_stock_since_last_deal=True,
        last_deal=_sent("949.99", 3),
        last_notification_id=7,
    )
    ev2 = _decide(config, h2)
    assert ev2 is not None
    assert ev2.reason is Reason.BACK_IN_STOCK


def test_newly_eligible_renotifies(config: Config) -> None:
    h = ListingHistory(
        seen_before=True, last_qualified=False, last_deal=_sent("949.99", 3), last_notification_id=7
    )
    ev = _decide(config, h)
    assert ev is not None
    assert ev.reason is Reason.NEWLY_ELIGIBLE


def test_repeat_interval(config: Config) -> None:
    h = ListingHistory(
        seen_before=True, last_qualified=True, last_deal=_sent("949.99", 24), last_notification_id=7
    )
    ev = _decide(config, h)
    assert ev is not None
    assert ev.reason is Reason.REPEAT


def test_failed_or_unverified_never_notifies(config: Config) -> None:
    assert _decide(config, ListingHistory(), status=ExtractionStatus.FAILED) is None
    assert _decide(config, ListingHistory(), identity_verified=False) is None


def test_dedup_key_stable_for_same_state_and_changes_after_send(config: Config) -> None:
    a = _decide(config, ListingHistory())
    b = _decide(config, ListingHistory())
    assert a is not None and b is not None
    assert a.dedup_key == b.dedup_key
    later = _decide(
        config,
        ListingHistory(last_qualified=False, last_deal=_sent("949.99", 1), last_notification_id=1),
    )
    assert later is not None
    assert later.dedup_key != a.dedup_key


def test_restock_and_new_listing_events_are_opt_in(config: Config) -> None:
    out_then_in = ListingHistory(seen_before=True, last_availability=Availability.OUT_OF_STOCK)
    expensive = {"price": "2000.00"}
    assert _decide(config, out_then_in, **expensive) is None
    cfg = CFG.model_copy(update={"notify_on_restock": True})
    ev = _decide(config, out_then_in, cfg, **expensive)
    assert ev is not None
    assert ev.kind is EventKind.RESTOCK
    cfg2 = CFG.model_copy(update={"notify_on_new_listing": True})
    ev2 = _decide(config, ListingHistory(), cfg2, **expensive)
    assert ev2 is not None
    assert ev2.kind is EventKind.NEW_LISTING


def test_target_price_notifications_can_be_disabled(config: Config) -> None:
    cfg = CFG.model_copy(update={"notify_on_target_price": False})
    assert _decide(config, ListingHistory(), cfg) is None
