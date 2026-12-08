"""eBay, through the official Buy > Browse API (no HTML scraping).

Checked against eBay's published OpenAPI contract (buy_browse_v1_oas3.json, v1.20.4), the Buy
API field-filter reference and the condition-ID table on 2026-11-28; the fixtures in
tests/fixtures/ebay follow those schemas and are to be replaced by sanitized real responses
after the first live call.

- Auth: an OAuth application token (client-credentials grant, public `api_scope`), held in
  memory and renewed 5 minutes before it expires. EBAY_CLIENT_ID / EBAY_CLIENT_SECRET come
  from the environment and never appear in errors or logs.
- Discovery and checks both run one `item_summary/search` per product: Buy It Now, the
  product's accepted conditions, deliverable to the US, in the graphics card category, between
  a quarter of its max_price and its max_price, cheapest first. Search results are cached per
  product for a few minutes, so a check run makes one search per product however many listings
  it tracks. With `offer_within_percent` set there is a second search, for listings above
  max_price that take offers. (Batch getItems is a limited release for select partners, so
  re-fetching every listing would cost a call each.)
- A tracked listing missing from those results (its price rose above max_price, or it ended)
  is fetched on its own with `get_item_by_legacy_id`. One that has ended is remembered and not
  fetched again by this process.
- Seller usernames are never stored: the keyset is exempt from eBay's account-deletion
  notifications on that basis ("Not persisting eBay data"). Only the feedback score and
  percentage are kept.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx

from bargain_goblin.adapters.base import AdapterUnavailable, ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.config import Config, Product
from bargain_goblin.models import (
    Availability,
    Condition,
    ErrorKind,
    ExtractionStrategy,
    Observation,
    Shipping,
)
from bargain_goblin.rules import offer_ceiling

log = logging.getLogger(__name__)

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
API = "https://api.ebay.com/buy/browse/v1"
SCOPE = "https://api.ebay.com/oauth/api_scope"
MARKETPLACE = "EBAY_US"
SEARCH_TTL_SECONDS = 300.0
TOKEN_MARGIN_SECONDS = 300.0
SEARCH_LIMIT = "50"
# The search returns the cheapest 50, which without these are all cables, stickers and heatsinks
# (first live run, 2026-12-08: all 16 "deals"). Every tracked product is a graphics card; another
# kind of product needs the category made configurable.
GRAPHICS_CARDS_CATEGORY = "27386"
# A card under this share of its max_price is an accessory, a broken card or a scam.
PRICE_FLOOR_SHARE = Decimal("0.25")

# eBay condition IDs (US marketplace). Anything not listed is UNKNOWN, which never qualifies:
# 1750 "New with defects", 7000 "For parts or not working".
_CONDITION_BY_ID = {
    "1000": Condition.NEW,
    "1500": Condition.OPEN_BOX,  # "New other (see details)" / open box
    "2000": Condition.REFURBISHED,  # Certified
    "2010": Condition.REFURBISHED,  # Excellent
    "2020": Condition.REFURBISHED,  # Very Good
    "2030": Condition.REFURBISHED,  # Good
    "2500": Condition.REFURBISHED,  # Seller refurbished
    "3000": Condition.USED,
    "4000": Condition.USED,  # Very Good
    "5000": Condition.USED,  # Good
    "6000": Condition.USED,  # Acceptable
}
_IDS_BY_CONDITION: dict[Condition, list[str]] = {}
for _id, _cond in _CONDITION_BY_ID.items():
    _IDS_BY_CONDITION.setdefault(_cond, []).append(_id)

_LEGACY_ID = re.compile(r"/itm/(?:[^/]+/)?(\d{9,15})(?:[/?#]|$)")


def legacy_id(url: str) -> str | None:
    """The numeric listing id in an eBay item URL (/itm/<id> or /itm/<slug>/<id>)."""
    m = _LEGACY_ID.search(urlsplit(url).path + "/")
    return m.group(1) if m else None


def canonical_url(item_id: str) -> str:
    return f"https://www.ebay.com/itm/{item_id}"


def condition_filter(conditions: list[Condition]) -> str | None:
    ids = [i for c in conditions for i in _IDS_BY_CONDITION.get(c, [])]
    return "conditionIds:{" + "|".join(ids) + "}" if ids else None


def search_filter(product: Product) -> str:
    parts = ["buyingOptions:{FIXED_PRICE}", "deliveryCountry:US"]
    cond = condition_filter(product.purchase.condition)
    if cond:
        parts.append(cond)
    if product.purchase.max_price is not None:
        floor = (product.purchase.max_price * PRICE_FLOOR_SHARE).quantize(Decimal("1"))
        parts += [f"price:[{floor}..{product.purchase.max_price}]", "priceCurrency:USD"]
    return ",".join(parts)


def offer_filter(product: Product, ceiling: Decimal) -> str:
    """Listings priced between max_price and the offer ceiling that take offers. A search of
    its own: in the main one, cheapest first, they would be the first cut at the result limit."""
    parts = ["buyingOptions:{BEST_OFFER}", "deliveryCountry:US"]
    cond = condition_filter(product.purchase.condition)
    if cond:
        parts.append(cond)
    parts += [f"price:[{product.purchase.max_price}..{ceiling}]", "priceCurrency:USD"]
    return ",".join(parts)


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _shipping(item: Mapping[str, Any], *, ships_us: bool) -> tuple[Shipping, Decimal | None]:
    """Shipping state and the cheapest fixed cost. A search filtered to deliveryCountry:US
    establishes that the item ships here; a calculated cost stays unknown."""
    costs = [
        _decimal((o.get("shippingCost") or {}).get("value"))
        for o in item.get("shippingOptions") or []
        if o.get("shippingCostType") == "FIXED"
        and (o.get("shippingCost") or {}).get("currency", "USD") == "USD"
    ]
    known = [c for c in costs if c is not None]
    cost = min(known) if known else None
    if ships_us or item.get("shippingOptions"):
        return Shipping.AVAILABLE, cost
    return Shipping.UNKNOWN, cost


def _availability(item: Mapping[str, Any]) -> Availability:
    statuses = {
        a.get("estimatedAvailabilityStatus") for a in item.get("estimatedAvailabilities") or []
    }
    if statuses & {"IN_STOCK", "LIMITED_STOCK"}:
        return Availability.IN_STOCK
    if "OUT_OF_STOCK" in statuses:
        return Availability.OUT_OF_STOCK
    return Availability.UNKNOWN


def _ended(item: Mapping[str, Any], now: datetime) -> bool:
    end = item.get("itemEndDate")
    if not end:
        return False
    try:
        return datetime.fromisoformat(str(end).replace("Z", "+00:00")) <= now
    except ValueError:
        return False


def to_observation(
    item: Mapping[str, Any],
    product_id: str,
    *,
    from_search: bool,
    now: datetime | None = None,
) -> Observation:
    """Map an ItemSummary (search) or Item (get_item_by_legacy_id) to an Observation.

    From search: the listing is live Buy It Now and deliverable to the US (the query's
    filters say so), so it is in stock and ships. From a single-item fetch, availability comes
    from estimatedAvailabilities and shipping from its options; unknown stays unknown.
    """
    now = now or datetime.now(UTC)
    item_id = str(item.get("legacyItemId") or "")
    if not item_id or not item.get("title"):
        raise ScrapeError(ErrorKind.INVALID_RESPONSE, "item without legacyItemId or title")
    price = item.get("price") or {}
    seller = item.get("seller") or {}
    shipping, cost = _shipping(item, ships_us=from_search)
    if "FIXED_PRICE" not in (item.get("buyingOptions") or []):
        availability = Availability.UNKNOWN  # auction-only: not something to buy now
    elif from_search:
        availability = Availability.IN_STOCK
    else:
        availability = _availability(item)
    score = seller.get("feedbackScore")
    return Observation(
        product_id=product_id,
        retailer="ebay",
        url=canonical_url(item_id),
        title=str(item["title"]),
        retailer_sku=item_id,
        seller=None,  # never stored (account-deletion exemption)
        is_marketplace=True,
        seller_feedback_score=int(score)
        if isinstance(score, int | str) and str(score).isdigit()
        else None,
        seller_feedback_percent=_decimal(seller.get("feedbackPercentage")),
        condition=_CONDITION_BY_ID.get(str(item.get("conditionId")), Condition.UNKNOWN),
        price=_decimal(price.get("value")),
        currency=str(price.get("currency") or "USD"),
        shipping_cost=cost,
        accepts_offers="BEST_OFFER" in (item.get("buyingOptions") or []),
        availability=availability,
        shipping=shipping,
        pickup=Shipping.UNKNOWN,
        observed_at=now,
        strategy=ExtractionStrategy.API,
    )


class EbayAdapter:
    name = "ebay"
    support = SupportLevel.FIXTURE_TESTED
    can_discover = True

    def __init__(
        self,
        config: Config,
        client: httpx.AsyncClient,
        http: PoliteFetcher | None = None,
        env: Mapping[str, str] = os.environ,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._client_id = env.get("EBAY_CLIENT_ID", "").strip()
        self._client_secret = env.get("EBAY_CLIENT_SECRET", "").strip()
        if not self._client_id or not self._client_secret:
            raise AdapterUnavailable("EBAY_CLIENT_ID and EBAY_CLIENT_SECRET are not set")
        retailer = config.retailers.get("ebay")
        self._retailer = retailer
        interval = retailer.min_request_interval_seconds if retailer else 1.0
        self._client = client
        self._http = http or PoliteFetcher(client, self.name, interval)
        self._monotonic = monotonic
        self._token: str | None = None
        self._token_expires = 0.0
        self._searches: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
        self._ended: set[str] = set()

    def handles(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        return host == "ebay.com" or host.endswith(".ebay.com")

    def item_key(self, url: str) -> str:
        return legacy_id(url) or url

    async def _get_token(self) -> str:
        if self._token and self._monotonic() < self._token_expires:
            return self._token
        basic = base64.b64encode(f"{self._client_id}:{self._client_secret}".encode()).decode()
        try:
            resp = await self._client.post(
                TOKEN_URL,
                headers={
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "client_credentials", "scope": SCOPE},
            )
        except httpx.HTTPError as exc:
            raise ScrapeError(ErrorKind.NETWORK, f"token request: {type(exc).__name__}") from None
        if resp.status_code in (400, 401):
            # Never echo the response: keep credentials and eBay's details out of errors.
            raise ScrapeError(
                ErrorKind.ACCESS_DENIED,
                f"token request rejected (HTTP {resp.status_code}): check the keyset",
            )
        if not resp.is_success:
            raise ScrapeError(ErrorKind.NETWORK, f"token request: HTTP {resp.status_code}")
        try:
            body = resp.json()
            token, ttl = str(body["access_token"]), float(body["expires_in"])
        except (ValueError, KeyError, TypeError):
            raise ScrapeError(ErrorKind.INVALID_RESPONSE, "token response unreadable") from None
        self._token = token
        self._token_expires = self._monotonic() + max(0.0, ttl - TOKEN_MARGIN_SECONDS)
        return token

    async def _api(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        for attempt in (1, 2):
            token = await self._get_token()
            headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE}
            try:
                resp = await self._http.get(f"{API}{path}", params=params, headers=headers)
            except ScrapeError as exc:
                if attempt == 1 and exc.kind is ErrorKind.ACCESS_DENIED and "401" in exc.detail:
                    self._token = None  # revoked or expired early: one fresh token, once
                    continue
                raise
            try:
                body = resp.json()
            except ValueError:
                raise ScrapeError(ErrorKind.INVALID_RESPONSE, "response is not JSON") from None
            if not isinstance(body, dict):
                raise ScrapeError(ErrorKind.INVALID_RESPONSE, "response is not an object")
            return body
        raise ScrapeError(ErrorKind.ACCESS_DENIED, "token refused twice")  # pragma: no cover

    async def _search(self, product: Product) -> dict[str, dict[str, Any]]:
        cached = self._searches.get(product.id)
        if cached and self._monotonic() - cached[0] < SEARCH_TTL_SECONDS:
            return cached[1]
        filters = [search_filter(product)]
        ceiling = offer_ceiling(product, self._retailer)
        if ceiling is not None:
            filters.append(offer_filter(product, ceiling))
        found: dict[str, dict[str, Any]] = {}
        for search in filters:
            body = await self._api(
                "/item_summary/search",
                {
                    "q": product.name[:100],
                    "category_ids": GRAPHICS_CARDS_CATEGORY,
                    "filter": search,
                    "sort": "price",
                    "limit": SEARCH_LIMIT,
                },
            )
            for item in body.get("itemSummaries") or []:
                if isinstance(item, dict) and item.get("legacyItemId"):
                    found[str(item["legacyItemId"])] = item
        self._searches[product.id] = (self._monotonic(), found)
        return found

    async def discover(self, product: Product) -> list[Observation]:
        found = await self._search(product)
        out: list[Observation] = []
        for summary in found.values():
            try:
                out.append(to_observation(summary, product.id, from_search=True))
            except ScrapeError as exc:
                log.warning(
                    "ebay result skipped", extra={"product": product.id, "detail": exc.detail}
                )
        return out

    async def fetch(self, url: str, product: Product) -> Observation:
        item_id = legacy_id(url)
        if item_id is None:
            raise ScrapeError(ErrorKind.INVALID_RESPONSE, "not an eBay item URL")
        if item_id in self._ended:
            raise ScrapeError(ErrorKind.REMOVED, "listing ended")
        summary = (await self._search(product)).get(item_id)
        if summary is not None:
            return to_observation(summary, product.id, from_search=True)
        # Not in the product's search: its price is above max_price, it no longer matches the
        # filters, or it ended. Ask for that one listing.
        try:
            item = await self._api("/item/get_item_by_legacy_id", {"legacy_item_id": item_id})
        except ScrapeError as exc:
            if exc.kind is ErrorKind.REMOVED:
                self._ended.add(item_id)
            raise
        now = datetime.now(UTC)
        if _ended(item, now):
            self._ended.add(item_id)
            raise ScrapeError(ErrorKind.REMOVED, "listing ended")
        return to_observation(item, product.id, from_search=False, now=now)
