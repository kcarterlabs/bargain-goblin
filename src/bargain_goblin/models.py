"""Normalized observation model shared by adapters, the rules engine and persistence.

Money is always Decimal. Nothing in this module (or anything that makes a purchasing
decision) may convert a price to float.
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, field_validator

CENT = Decimal("0.01")


class Availability(enum.StrEnum):
    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    BACKORDERED = "backordered"
    PREORDER = "preorder"
    UNKNOWN = "unknown"


class Shipping(enum.StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class Condition(enum.StrEnum):
    NEW = "new"
    REFURBISHED = "refurbished"
    USED = "used"
    OPEN_BOX = "open_box"
    UNKNOWN = "unknown"


class ExtractionStrategy(enum.StrEnum):
    API = "api"
    JSON_LD = "json_ld"
    EMBEDDED_DATA = "embedded_data"
    HTML = "html"
    BROWSER = "browser"


class ExtractionStatus(enum.StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class ErrorKind(enum.StrEnum):
    """Why a scrape did not produce a usable observation. Never implies out of stock."""

    NETWORK = "network"
    RATE_LIMITED = "rate_limited"
    ACCESS_DENIED = "access_denied"
    INVALID_RESPONSE = "invalid_response"
    PARSER = "parser"
    IDENTITY_MISMATCH = "identity_mismatch"
    UNKNOWN_AVAILABILITY = "unknown_availability"
    REMOVED = "removed"


def parse_money(value: object) -> Decimal:
    """Parse a retailer price ("$1,299.99", "1299.99", 1299, Decimal) to a 2-place Decimal.

    Floats are rejected: by the time a price reaches us as a float it may already be
    inexact, and silently accepting one hides that.
    """
    if isinstance(value, (bool, float)):
        raise ValueError(f"refusing to parse money from {type(value).__name__}: {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("$", "").replace("USD", "").strip()
        if not cleaned:
            raise ValueError("empty price string")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"not a price: {value!r}") from exc
    else:
        raise ValueError(f"cannot parse money from {type(value).__name__}")
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"price must be a finite, non-negative amount: {value!r}")
    return dec.quantize(CENT, rounding=ROUND_HALF_UP)


def _money_or_none(value: object) -> Decimal | None:
    return None if value is None else parse_money(value)


def utcnow() -> datetime:
    return datetime.now(UTC)


class Observation(BaseModel):
    """One look at one listing at one moment, as an adapter saw it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    product_id: str
    retailer: str
    url: str
    title: str
    manufacturer: str | None = None
    mpn: str | None = None
    retailer_sku: str | None = None
    seller: str | None = None
    is_marketplace: bool | None = None
    # Marketplace seller reputation, numbers only: eBay usernames are never stored (the
    # keyset is exempt from account-deletion notifications on that basis).
    seller_feedback_score: int | None = None
    seller_feedback_percent: Decimal | None = None
    condition: Condition = Condition.UNKNOWN
    price: Decimal | None = None
    list_price: Decimal | None = None
    currency: str = "USD"
    shipping_cost: Decimal | None = None
    # The listing takes offers (eBay Best Offer). None when the retailer has no such thing.
    accepts_offers: bool | None = None
    availability: Availability = Availability.UNKNOWN
    shipping: Shipping = Shipping.UNKNOWN
    pickup: Shipping = Shipping.UNKNOWN
    identity_verified: bool = False
    observed_at: datetime = Field(default_factory=utcnow)
    strategy: ExtractionStrategy
    status: ExtractionStatus = ExtractionStatus.OK

    @field_validator("price", "list_price", "shipping_cost", mode="before")
    @classmethod
    def _money(cls, value: object) -> Decimal | None:
        return _money_or_none(value)

    @field_validator("observed_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        return value

    @property
    def delivered_price(self) -> Decimal | None:
        """Price plus shipping before tax, only when both are known."""
        if self.price is None or self.shipping_cost is None:
            return None
        return self.price + self.shipping_cost


class ScrapeFailure(BaseModel):
    """A scrape that failed. Recorded separately so it can never look like a stock change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    retailer: str
    url: str | None
    product_id: str | None
    kind: ErrorKind
    detail: str
    observed_at: datetime = Field(default_factory=utcnow)
