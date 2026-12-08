"""Offer candidates: just above the target price, takes offers, passes everything else."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bargain_goblin.adapters.ebay import offer_filter, to_observation
from bargain_goblin.config import Notifications, Product, Retailer
from bargain_goblin.notify.base import format_event
from bargain_goblin.rules import (
    EventKind,
    ListingHistory,
    Reason,
    SentNotification,
    decide_notification,
    evaluate,
    offer_ceiling,
)

NOW = datetime(2026, 12, 8, tzinfo=UTC)
W6800 = Product.model_validate(
    {
        "id": "amd-radeon-pro-w6800",
        "name": "AMD Radeon Pro W6800",
        "manufacturer": "AMD",
        "match": {"include": ["W6800"], "brand_terms": ["Radeon"]},
        "purchase": {"max_price": 750, "condition": ["new", "used"]},
    }
)
EBAY = Retailer(allow_marketplace=True, offer_within_percent=Decimal(20))


def listing(price: str, options: tuple[str, ...] = ("FIXED_PRICE", "BEST_OFFER"), **extra):  # type: ignore[no-untyped-def]
    item = {
        "legacyItemId": "110000000009",
        "title": "AMD Radeon Pro W6800 32GB",
        "price": {"value": price, "currency": "USD"},
        "buyingOptions": list(options),
        "conditionId": "3000",
        "seller": {"feedbackScore": 500, "feedbackPercentage": "99.9"},
    }
    obs = to_observation(item, W6800.id, from_search=True, now=NOW)
    return obs.model_copy(update={"identity_verified": True, **extra})


def test_close_and_takes_offers_is_a_candidate_not_a_deal() -> None:
    d = evaluate(listing("899.00"), W6800, EBAY, None)
    assert d.offer_candidate and not d.qualifies
    assert offer_ceiling(W6800, EBAY) == Decimal("900.00")


def test_not_a_candidate() -> None:
    for obs in (
        listing("901.00"),  # too far above
        listing("899.00", ("FIXED_PRICE",)),  # no offers
        listing("899.00", identity_verified=False),
    ):
        assert not evaluate(obs, W6800, EBAY, None).offer_candidate
    # Another rule fails too (a condition the product doesn't accept).
    refurbished_only = W6800.model_copy(
        update={"purchase": W6800.purchase.model_copy(update={"condition": []})}
    )
    assert not evaluate(listing("899.00"), refurbished_only, EBAY, None).offer_candidate
    # Offers switched off.
    off = Retailer(allow_marketplace=True)
    assert not evaluate(listing("899.00"), W6800, off, None).offer_candidate


def test_at_the_target_price_it_is_simply_a_deal() -> None:
    d = evaluate(listing("750.00"), W6800, EBAY, None)
    assert d.qualifies and not d.offer_candidate


def test_alerts_once_then_only_on_a_price_drop() -> None:
    cfg = Notifications(notify_on_price_drop_percent=Decimal(5))

    def event(price: str, history: ListingHistory):  # type: ignore[no-untyped-def]
        obs = listing(price)
        return decide_notification(obs, evaluate(obs, W6800, EBAY, None), history, cfg, NOW)

    first = event("899.00", ListingHistory())
    assert first and first.kind is EventKind.OFFER and first.reason is Reason.OFFER
    sent = SentNotification(1, EventKind.OFFER, Decimal("899.00"), NOW - timedelta(days=30))
    assert event("899.00", ListingHistory(last_offer=sent, last_notification_id=1)) is None
    assert event("840.00", ListingHistory(last_offer=sent, last_notification_id=1))


def test_the_message_says_what_to_offer() -> None:
    obs = listing("899.00")
    d = evaluate(obs, W6800, EBAY, None)
    event = decide_notification(obs, d, ListingHistory(), Notifications(), NOW)
    assert event
    msg = format_event(W6800, obs, event, None, "America/Los_Angeles")
    assert msg.title.startswith("Make an offer: AMD Radeon Pro W6800 $899.00")
    assert "Offering $750.00 is 17% under the asking price" in msg.body
    assert msg.priority == "default"


def test_offer_search_asks_only_for_the_band_that_takes_offers() -> None:
    f = offer_filter(W6800, Decimal("900.00"))
    assert "buyingOptions:{BEST_OFFER}" in f
    assert "price:[750.00..900.00]" in f
