"""Purchasing rules and notification decisions. Pure functions: no I/O, no clock reads.

Strictness: any rule that needs a fact (stock, shipping, seller, identity, price) fails
when that fact is unknown. Unknown is never treated as the favourable answer.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from bargain_goblin.config import Notifications, Product, Retailer
from bargain_goblin.models import Availability, ExtractionStatus, Observation, Shipping

HUNDRED = Decimal(100)


@dataclass(frozen=True)
class Decision:
    qualifies: bool
    failures: tuple[str, ...]
    # Qualifies at or below the product's exceptional_price (never when it doesn't qualify).
    exceptional: bool = False
    exceptional_price: Decimal | None = None
    # Doesn't qualify only because of its price, which is close enough to offer under.
    offer_candidate: bool = False


def offer_ceiling(product: Product, retailer: Retailer | None) -> Decimal | None:
    """The highest asking price worth making an offer on, if offers are wanted at all."""
    top = product.purchase.max_price
    if retailer is None or retailer.offer_within_percent is None or top is None:
        return None
    return (top * (HUNDRED + retailer.offer_within_percent) / HUNDRED).quantize(Decimal("0.01"))


def _drop_percent(old: Decimal, new: Decimal) -> Decimal:
    if old <= 0:
        return Decimal(0)
    return (old - new) * HUNDRED / old


def evaluate(
    obs: Observation,
    product: Product,
    retailer: Retailer,
    previous_price: Decimal | None,
) -> Decision:
    """Check one observation against a product's purchase criteria."""
    rules = product.purchase
    failures: list[str] = []

    if obs.status is ExtractionStatus.FAILED:
        failures.append("extraction failed")
    if not obs.identity_verified:
        failures.append("product identity not verified")
    if obs.currency != "USD":
        failures.append(f"currency {obs.currency} not supported")

    too_dear: str | None = None
    if obs.price is None:
        failures.append("price unknown")
    elif rules.max_price is not None and obs.price > rules.max_price:
        too_dear = f"price {obs.price} above max {rules.max_price}"
        failures.append(too_dear)

    if rules.max_delivered_price is not None:
        delivered = obs.delivered_price
        if delivered is None:
            failures.append("delivered price unknown")
        elif delivered > rules.max_delivered_price:
            failures.append(f"delivered {delivered} above max {rules.max_delivered_price}")

    if rules.min_drop_percent is not None:
        if previous_price is None or obs.price is None:
            failures.append("no previous price to compare drop against")
        elif _drop_percent(previous_price, obs.price) < rules.min_drop_percent:
            failures.append(f"drop below {rules.min_drop_percent}%")

    if obs.condition not in rules.condition:
        failures.append(f"condition {obs.condition} not accepted")

    if rules.require_in_stock and obs.availability is not Availability.IN_STOCK:
        failures.append(f"availability is {obs.availability}")

    if rules.require_shipping and obs.shipping is not Shipping.AVAILABLE:
        failures.append(f"shipping is {obs.shipping}")

    # Pickup-only: shipping not confirmed while pickup is (or may be) the only option.
    if (
        not retailer.allow_pickup_only
        and obs.shipping is not Shipping.AVAILABLE
        and obs.pickup is not Shipping.UNAVAILABLE
    ):
        failures.append("may be pickup-only")

    if not retailer.allow_marketplace and obs.is_marketplace is not False:
        failures.append(
            "marketplace seller" if obs.is_marketplace else "marketplace status unknown"
        )

    if rules.retailers is not None and obs.retailer not in rules.retailers:
        failures.append(f"retailer {obs.retailer} not in allowlist")

    if retailer.min_seller_feedback_score is not None:
        if obs.seller_feedback_score is None:
            failures.append("seller feedback score unknown")
        elif obs.seller_feedback_score < retailer.min_seller_feedback_score:
            failures.append(
                f"seller feedback score {obs.seller_feedback_score}"
                f" below {retailer.min_seller_feedback_score}"
            )
    if retailer.min_seller_feedback_percent is not None:
        if obs.seller_feedback_percent is None:
            failures.append("seller feedback percent unknown")
        elif obs.seller_feedback_percent < retailer.min_seller_feedback_percent:
            failures.append(
                f"seller feedback {obs.seller_feedback_percent}%"
                f" below {retailer.min_seller_feedback_percent}%"
            )
    if rules.sellers is not None:
        allowed = {s.casefold() for s in rules.sellers}
        if obs.seller is None:
            failures.append("seller unknown")
        elif obs.seller.casefold() not in allowed:
            failures.append(f"seller {obs.seller} not in allowlist")

    qualifies = not failures
    tier = rules.exceptional_price
    ceiling = offer_ceiling(product, retailer)
    offer = (
        ceiling is not None
        and obs.accepts_offers is True
        and too_dear is not None
        and failures == [too_dear]
        and obs.price is not None
        and obs.price <= ceiling
    )
    return Decision(
        offer_candidate=offer,
        qualifies=qualifies,
        failures=tuple(failures),
        exceptional=qualifies and tier is not None and obs.price is not None and obs.price <= tier,
        exceptional_price=tier,
    )


class EventKind(enum.StrEnum):
    DEAL = "deal"
    RESTOCK = "restock"
    NEW_LISTING = "new_listing"
    OFFER = "offer"


class Reason(enum.StrEnum):
    FIRST = "first_qualifying"
    NEWLY_ELIGIBLE = "newly_eligible"
    PRICE_DROP = "price_drop"
    EXCEPTIONAL = "exceptional_price"
    BACK_IN_STOCK = "back_in_stock"
    REPEAT = "repeat_interval"
    RESTOCK = "restock"
    NEW_LISTING = "new_listing"
    OFFER = "offer_candidate"


@dataclass(frozen=True)
class SentNotification:
    id: int
    kind: EventKind
    price: Decimal | None
    sent_at: datetime


@dataclass(frozen=True)
class ListingHistory:
    """What we knew about a listing before this observation (from the database)."""

    seen_before: bool = False
    last_availability: Availability | None = None
    last_qualified: bool | None = None
    went_out_of_stock_since_last_deal: bool = False
    last_deal: SentNotification | None = None
    last_offer: SentNotification | None = None
    last_notification_id: int = 0  # newest notification of any kind for this listing


@dataclass(frozen=True)
class NotifyEvent:
    kind: EventKind
    reason: Reason
    dedup_key: str
    exceptional: bool = False


def _key(kind: EventKind, obs: Observation, after_id: int) -> str:
    # Same state + same previous notification => same key, so two overlapping runs collide
    # on the notifications table's unique constraint instead of both sending. Once one is
    # sent, after_id changes and the next event gets a fresh key.
    return f"{kind}|{obs.price}|{obs.availability}|after:{after_id}"


def decide_notification(
    obs: Observation,
    decision: Decision,
    history: ListingHistory,
    cfg: Notifications,
    now: datetime,
) -> NotifyEvent | None:
    """Return the single most important event to send for this observation, or None."""
    if obs.status is ExtractionStatus.FAILED or not obs.identity_verified:
        return None

    if decision.qualifies and cfg.notify_on_target_price:
        last = history.last_deal
        reason: Reason | None = None
        if last is None:
            reason = Reason.FIRST
        elif history.went_out_of_stock_since_last_deal:
            reason = Reason.BACK_IN_STOCK
        elif history.last_qualified is False:
            reason = Reason.NEWLY_ELIGIBLE
        elif (
            decision.exceptional
            and decision.exceptional_price is not None
            and (last.price is None or last.price > decision.exceptional_price)
        ):
            # The last alert was only at the good price; this one is exceptional.
            reason = Reason.EXCEPTIONAL
        elif (
            last.price is not None
            and obs.price is not None
            and _drop_percent(last.price, obs.price) >= cfg.notify_on_price_drop_percent
        ):
            reason = Reason.PRICE_DROP
        elif now - last.sent_at >= timedelta(hours=cfg.cooldown_hours):
            reason = Reason.REPEAT
        if reason is not None:
            key = _key(EventKind.DEAL, obs, history.last_notification_id)
            return NotifyEvent(EventKind.DEAL, reason, key, exceptional=decision.exceptional)

    if decision.offer_candidate:
        # Once per listing, and again only if the asking price comes down: no daily reminders.
        asked = history.last_offer
        if asked is None or (
            asked.price is not None
            and obs.price is not None
            and _drop_percent(asked.price, obs.price) >= cfg.notify_on_price_drop_percent
        ):
            key = _key(EventKind.OFFER, obs, history.last_notification_id)
            return NotifyEvent(EventKind.OFFER, Reason.OFFER, key)

    if (
        cfg.notify_on_restock
        and obs.availability is Availability.IN_STOCK
        and history.last_availability in (Availability.OUT_OF_STOCK, Availability.BACKORDERED)
    ):
        key = _key(EventKind.RESTOCK, obs, history.last_notification_id)
        return NotifyEvent(EventKind.RESTOCK, Reason.RESTOCK, key)

    if cfg.notify_on_new_listing and not history.seen_before:
        key = _key(EventKind.NEW_LISTING, obs, history.last_notification_id)
        return NotifyEvent(EventKind.NEW_LISTING, Reason.NEW_LISTING, key)

    return None
