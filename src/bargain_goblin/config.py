"""YAML configuration: ${ENV} substitution, then strict Pydantic validation."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationError,
    field_validator,
    model_validator,
)

from bargain_goblin.models import Condition, parse_money

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

KNOWN_RETAILERS = (
    "newegg",
    "bhphoto",
    "microcenter",
    "provantage",
    "ebay",
    "altatechnologies",
    "savemyserver",
    "centralcomputer",
    "unixsurplus",
    "serversupply",
    "techmikeny",
)


class ConfigError(Exception):
    """Configuration could not be loaded or is invalid. The message is user-facing."""


def substitute_env(text: str, env: Mapping[str, str]) -> str:
    """Replace ${VAR} and ${VAR:-default}. A missing VAR without a default is an error."""
    missing: list[str] = []

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in env:
            return env[name]
        if default is not None:
            return default
        missing.append(name)
        return ""

    result = _ENV_RE.sub(repl, text)
    if missing:
        names = ", ".join(sorted(set(missing)))
        raise ConfigError(f"environment variable(s) not set: {names}")
    return result


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Money = Annotated[Decimal, Field(ge=0)]


def _money(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, float):
        # YAML parses 999.99 as a float. Go through its shortest repr, which is exact for
        # any price with two decimals, instead of Decimal(float) which is not.
        value = repr(value)
    return parse_money(value)


class Settings(_Strict):
    timezone: str = "UTC"
    currency: str = "USD"
    destination_zip: str | None = None
    request_timeout_seconds: float = Field(default=30, gt=0, le=300)
    max_concurrent_requests: int = Field(default=4, ge=1, le=32)
    max_concurrent_browsers: int = Field(default=1, ge=0, le=4)
    stale_after_hours: int = Field(default=6, ge=1)
    user_agent: str = "bargain-goblin/0.1 (+self-hosted price monitor)"

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @field_validator("currency")
    @classmethod
    def _currency(cls, value: str) -> str:
        if value != "USD":
            raise ValueError("only USD is supported")
        return value


class Schedules(_Strict):
    price_check: str = "*/30 * * * *"
    product_discovery: str = "0 */6 * * *"
    prune: str = "15 3 * * *"

    @field_validator("price_check", "product_discovery", "prune")
    @classmethod
    def _cron(cls, value: str) -> str:
        if not croniter.is_valid(value):
            raise ValueError(f"not a valid cron expression: {value!r}")
        return value


class Retention(_Strict):
    observations_days: int = Field(default=365, ge=1)
    executions_days: int = Field(default=30, ge=1)


class Match(_Strict):
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    mpns: list[str] = Field(default_factory=list)
    # Words that stand in for the manufacturer's name in a title: partner cards are sold as
    # "ASUS ROG Strix GeForce RTX 3090" or "Sapphire Pulse Radeon RX 7900 XTX", without
    # NVIDIA/AMD. Any one of them (or the manufacturer) must be in the title.
    brand_terms: list[str] = Field(default_factory=list)


class Purchase(_Strict):
    max_price: Money | None = None
    # A second, lower tier: a qualifying listing at or below it is "exceptional", sent at the
    # highest ntfy priority, and a listing already alerted at max_price alerts again when it
    # drops to it. Needs max_price, and must not be above it.
    exceptional_price: Money | None = None
    max_delivered_price: Money | None = None
    min_drop_percent: Decimal | None = Field(default=None, gt=0, le=100)
    condition: list[Condition] = Field(default_factory=lambda: [Condition.NEW])
    require_in_stock: bool = True
    require_shipping: bool = True
    retailers: list[str] | None = None
    sellers: list[str] | None = None

    @field_validator("max_price", "exceptional_price", "max_delivered_price", mode="before")
    @classmethod
    def _m(cls, value: object) -> Decimal | None:
        return _money(value)

    @model_validator(mode="after")
    def _tiers(self) -> Purchase:
        if self.exceptional_price is not None:
            if self.max_price is None:
                raise ValueError("exceptional_price needs max_price")
            if self.exceptional_price > self.max_price:
                tier, top = self.exceptional_price, self.max_price
                raise ValueError(f"exceptional_price {tier} is above max_price {top}")
        return self


class Product(_Strict):
    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
    name: str
    manufacturer: str
    match: Match = Field(default_factory=Match)
    urls: list[HttpUrl] = Field(default_factory=list)
    purchase: Purchase = Field(default_factory=Purchase)


class Retailer(_Strict):
    enabled: bool = True
    allow_marketplace: bool = False
    allow_pickup_only: bool = False
    min_request_interval_seconds: float = Field(default=5, ge=0)
    # Marketplace seller reputation (eBay). When set, a listing whose seller's feedback is
    # unknown or below either minimum doesn't qualify.
    min_seller_feedback_score: int | None = Field(default=None, ge=0)
    min_seller_feedback_percent: Decimal | None = Field(default=None, ge=0, le=100)
    # "Close enough to make an offer" (eBay): a listing that takes offers, priced above a
    # product's max_price by no more than this percentage and passing every other rule, is
    # alerted as an offer candidate. Unset: off.
    offer_within_percent: Decimal | None = Field(default=None, gt=0, le=100)
    # Store-level facts an adapter can't read from the listing, declared by the owner:
    # online_only means the store has no counter, so a buyable listing ships (and is never
    # pickup-only); default_condition
    # applies when a listing's title doesn't state one (unset: unknown, which never qualifies).
    online_only: bool = False
    # Every in-stock listing can be shipped (a store chain that also ships online orders).
    # Implied by online_only. Without either, an adapter that can't read shipping says unknown.
    ships_to_home: bool = False
    default_condition: Condition | None = None

    @field_validator("min_seller_feedback_percent", "offer_within_percent", mode="before")
    @classmethod
    def _pct(cls, value: object) -> object:
        return repr(value) if isinstance(value, float) else value


class Ntfy(_Strict):
    url: HttpUrl
    priority: str = "high"
    tags: list[str] = Field(default_factory=lambda: ["moneybag"])
    token: str | None = None

    @field_validator("priority")
    @classmethod
    def _priority(cls, value: str) -> str:
        allowed = {"min", "low", "default", "high", "max", "urgent", "1", "2", "3", "4", "5"}
        if value not in allowed:
            raise ValueError(f"ntfy priority must be one of {sorted(allowed)}")
        return value


class Notifications(_Strict):
    cooldown_hours: int = Field(default=24, ge=1)
    notify_on_target_price: bool = True
    notify_on_restock: bool = False
    notify_on_new_listing: bool = False
    notify_on_price_drop_percent: Decimal = Field(default=Decimal(10), gt=0, le=100)
    max_attempts: int = Field(default=4, ge=1, le=10)
    ntfy: Ntfy | None = None


class Config(_Strict):
    settings: Settings = Field(default_factory=Settings)
    schedules: Schedules = Field(default_factory=Schedules)
    retention: Retention = Field(default_factory=Retention)
    products: list[Product]
    retailers: dict[str, Retailer] = Field(default_factory=dict)
    notifications: Notifications = Field(default_factory=Notifications)

    @field_validator("retailers")
    @classmethod
    def _known(cls, value: dict[str, Retailer]) -> dict[str, Retailer]:
        unknown = sorted(set(value) - set(KNOWN_RETAILERS))
        if unknown:
            raise ValueError(f"unknown retailer(s) {unknown}; known: {list(KNOWN_RETAILERS)}")
        return value

    @model_validator(mode="after")
    def _cross_checks(self) -> Config:
        ids = [p.id for p in self.products]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate product id(s): {dupes}")
        for product in self.products:
            for name in product.purchase.retailers or []:
                if name not in KNOWN_RETAILERS:
                    raise ValueError(f"product {product.id!r} allows unknown retailer {name!r}")
        return self

    def enabled_retailers(self) -> list[str]:
        return [name for name, r in self.retailers.items() if r.enabled]

    def product(self, product_id: str) -> Product:
        for p in self.products:
            if p.id == product_id:
                return p
        raise KeyError(product_id)


def _format_errors(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        lines.append(f"  {loc}: {err['msg']}")
    return "invalid configuration:\n" + "\n".join(lines)


def _expand(node: Any, env: Mapping[str, str]) -> Any:
    """Substitute ${VAR} in string values only: comments are ignored and an env value can't
    change the YAML structure."""
    if isinstance(node, str):
        return substitute_env(node, env)
    if isinstance(node, list):
        return [_expand(item, env) for item in node]
    if isinstance(node, dict):
        return {key: _expand(value, env) for key, value in node.items()}
    return node


def parse_config(text: str, env: Mapping[str, str] | None = None) -> Config:
    try:
        raw: Any = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be a YAML mapping")
    data = _expand(raw, os.environ if env is None else env)
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_errors(exc)) from exc


def load_config(path: Path, env: Mapping[str, str] | None = None) -> Config:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc.strerror}") from exc
    return parse_config(text, env)
