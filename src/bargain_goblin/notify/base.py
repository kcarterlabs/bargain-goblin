"""Notifier interface, message formatting and retrying delivery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo

from bargain_goblin.config import Product
from bargain_goblin.models import Observation
from bargain_goblin.retry import backoff_seconds
from bargain_goblin.rules import EventKind, NotifyEvent, Reason


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    click_url: str | None = None
    tags: tuple[str, ...] = ()
    priority: str | None = None  # None = the notifier's configured default


class DeliveryError(Exception):
    def __init__(self, message: str, *, retryable: bool, retry_after: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class Notifier(Protocol):
    name: str

    async def send(self, message: Message) -> None:
        """Deliver once. Raise DeliveryError on failure."""


@dataclass(frozen=True)
class DeliveryResult:
    sent: bool
    attempts: int
    error: str | None = None


Sleep = Callable[[float], Awaitable[None]]


@dataclass
class Deliverer:
    max_attempts: int = 4
    sleep: Sleep = asyncio.sleep
    backoff: Callable[[int], float] = field(default=backoff_seconds)

    async def deliver(self, notifier: Notifier, message: Message) -> DeliveryResult:
        last_error = "not attempted"
        for attempt in range(1, self.max_attempts + 1):
            try:
                await notifier.send(message)
                return DeliveryResult(sent=True, attempts=attempt)
            except DeliveryError as exc:
                last_error = str(exc)
                if not exc.retryable or attempt == self.max_attempts:
                    return DeliveryResult(sent=False, attempts=attempt, error=last_error)
                delay = exc.retry_after if exc.retry_after is not None else self.backoff(attempt)
                await self.sleep(delay)
        return DeliveryResult(sent=False, attempts=self.max_attempts, error=last_error)


_REASON_TEXT = {
    Reason.FIRST: "meets your criteria",
    Reason.NEWLY_ELIGIBLE: "now meets your criteria",
    Reason.PRICE_DROP: "dropped further",
    Reason.EXCEPTIONAL: "dropped to an exceptional price",
    Reason.BACK_IN_STOCK: "is back in stock",
    Reason.REPEAT: "still meets your criteria",
    Reason.RESTOCK: "is back in stock",
    Reason.NEW_LISTING: "new listing found",
    Reason.OFFER: "is close to your price and takes offers",
}


def _usd(value: Decimal | None) -> str:
    return "unknown" if value is None else f"${value:,.2f}"


def format_event(
    product: Product,
    obs: Observation,
    event: NotifyEvent,
    previous_price: Decimal | None,
    timezone: str,
) -> Message:
    retailer_seller = obs.retailer if not obs.seller else f"{obs.retailer} (sold by {obs.seller})"
    shipping = str(obs.shipping)
    if obs.shipping_cost is not None:
        shipping += " (free)" if obs.shipping_cost == 0 else f" ({_usd(obs.shipping_cost)})"
    when = obs.observed_at.astimezone(ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M %Z")
    lines = [
        f"{product.name} {_REASON_TEXT[event.reason]}",
        f"Retailer: {retailer_seller}",
        f"Price: {_usd(obs.price)} (previous {_usd(previous_price)}, "
        f"target {_usd(product.purchase.max_price)}"
        + (
            f", exceptional {_usd(product.purchase.exceptional_price)})"
            if product.purchase.exceptional_price is not None
            else ")"
        ),
        f"Availability: {obs.availability}",
        f"Shipping: {shipping}",
        f"Observed: {when}",
        obs.url,
    ]
    prefix = {
        EventKind.DEAL: "Deal",
        EventKind.RESTOCK: "Restock",
        EventKind.NEW_LISTING: "New",
        EventKind.OFFER: "Make an offer",
    }
    tags = {
        EventKind.DEAL: "moneybag",
        EventKind.RESTOCK: "package",
        EventKind.NEW_LISTING: "eyes",
        EventKind.OFFER: "handshake",
    }
    target = product.purchase.max_price
    if event.kind is EventKind.OFFER and obs.price and target is not None:
        under = ((obs.price - target) * 100 / obs.price).quantize(Decimal("1"))
        lines.insert(1, f"Offering {_usd(target)} is {under}% under the asking price")
    if event.exceptional:
        return Message(
            title=f"EXCEPTIONAL deal: {product.name} {_usd(obs.price)} at {obs.retailer}",
            body="\n".join(lines),
            click_url=obs.url,
            tags=("rotating_light", tags[event.kind]),
            priority="max",
        )
    return Message(
        title=f"{prefix[event.kind]}: {product.name} {_usd(obs.price)} at {obs.retailer}",
        body="\n".join(lines),
        click_url=obs.url,
        tags=(tags[event.kind],),
        priority=None if event.kind is EventKind.DEAL else "default",
    )
