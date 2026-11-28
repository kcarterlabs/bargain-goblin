"""Retailer adapter interface and registry.

An adapter turns a product page (or a catalog search) into Observations. It does not
decide identity, purchase eligibility or notifications; the engine does that.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import httpx

from bargain_goblin.config import Config, Product
from bargain_goblin.models import ErrorKind, Observation


class SupportLevel(enum.StrEnum):
    SUPPORTED = "supported"  # live-verified
    FIXTURE_TESTED = "fixture_tested"  # parses saved pages; not yet verified live
    DEGRADED = "degraded"  # partially works (e.g. no discovery); see known limitations
    UNSUPPORTED = "unsupported"  # cannot be monitored by permitted means
    NOT_IMPLEMENTED = "not_implemented"


RUNNABLE = (SupportLevel.SUPPORTED, SupportLevel.FIXTURE_TESTED, SupportLevel.DEGRADED)


class ScrapeError(Exception):
    def __init__(self, kind: ErrorKind, detail: str, *, retry_after: float | None = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.retry_after = retry_after


class AdapterUnavailable(Exception):
    """Raised by a factory when its adapter can't run here (e.g. no API credentials). The
    retailer is skipped and reported with this message, never simulated."""


class RetailerAdapter(Protocol):
    name: str
    support: SupportLevel
    can_discover: bool

    def handles(self, url: str) -> bool:
        """True if this URL belongs to this retailer."""

    def item_key(self, url: str) -> str:
        """Stable identity of the listing behind a URL (e.g. the retailer's item id), so two
        spellings of the same product URL are only checked once per run."""

    async def fetch(self, url: str, product: Product) -> Observation:
        """Scrape one product page. Raise ScrapeError, never return a fake observation."""

    async def discover(self, product: Product) -> list[Observation]:
        """Search the catalog for listings that may be this product."""


AdapterFactory = Callable[[Config, httpx.AsyncClient], RetailerAdapter]


@dataclass(frozen=True)
class RegistryEntry:
    support: SupportLevel
    note: str
    factory: AdapterFactory | None = None


# Every retailer the config may name. An entry without a factory is skipped with its note
# logged and recorded in the run summary; it is never simulated.
REGISTRY: dict[str, RegistryEntry] = {
    "newegg": RegistryEntry(SupportLevel.NOT_IMPLEMENTED, "adapter not written yet (Phase 2)"),
    "bhphoto": RegistryEntry(SupportLevel.NOT_IMPLEMENTED, "adapter not written yet (Phase 2)"),
    "microcenter": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "JSON-LD + buying panel; web (ship-to-home) offer only, no store selected",
        lambda config, client: _microcenter(config, client),
    ),
    "provantage": RegistryEntry(SupportLevel.NOT_IMPLEMENTED, "adapter not written yet (Phase 2)"),
    "ebay": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "Browse API (application token); Buy It Now only; seller usernames never stored",
        lambda config, client: _ebay(config, client),
    ),
    # Shopify stores: one entry each, the same adapter (adapters/shopify.py).
    "altatechnologies": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "Shopify predictive search; GPUs often as variants; $0.00 = request a quote",
        lambda config, client: _shopify(
            "altatechnologies", "https://altatechnologies.com", config, client
        ),
    ),
    "savemyserver": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "Shopify predictive search; mostly whole servers",
        lambda config, client: _shopify("savemyserver", "https://savemyserver.com", config, client),
    ),
    # No allowed search page: product sitemap for discovery, JSON-LD for prices
    # (adapters/sitemap.py).
    "centralcomputer": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "sitemap discovery + JSON-LD; shipping only if declared (ships_to_home)",
        lambda config, client: _sitemap("centralcomputer", config, client),
    ),
    "unixsurplus": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "sitemap discovery + JSON-LD; condition/shipping from the page details (not JSON-LD)",
        lambda config, client: _sitemap("unixsurplus", config, client),
    ),
    "serversupply": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "own search page + JSON-LD; availability from the page (JSON-LD InStock not trusted)",
        lambda config, client: _sitemap("serversupply", config, client),
    ),
    "techmikeny": RegistryEntry(
        SupportLevel.FIXTURE_TESTED,
        "headless Shopify: GPU collection pages + JSON-LD; condition/shipping declared",
        lambda config, client: _sitemap("techmikeny", config, client),
    ),
}


def _microcenter(config: Config, client: httpx.AsyncClient) -> RetailerAdapter:
    from bargain_goblin.adapters.microcenter import MicroCenterAdapter  # avoid import cycle

    return MicroCenterAdapter(config, client)


def _ebay(config: Config, client: httpx.AsyncClient) -> RetailerAdapter:
    from bargain_goblin.adapters.ebay import EbayAdapter  # avoid import cycle

    return EbayAdapter(config, client)


def _shopify(name: str, base: str, config: Config, client: httpx.AsyncClient) -> RetailerAdapter:
    from bargain_goblin.adapters.shopify import ShopifyAdapter  # avoid import cycle

    return ShopifyAdapter(name, base, config, client)


def _sitemap(name: str, config: Config, client: httpx.AsyncClient) -> RetailerAdapter:
    from bargain_goblin.adapters.serversupply import ServerSupplyAdapter
    from bargain_goblin.adapters.sitemap import (  # avoid import cycle
        CentralComputersAdapter,
        UnixSurplusAdapter,
    )
    from bargain_goblin.adapters.techmikeny import TechMikeNyAdapter

    cls = {
        "centralcomputer": CentralComputersAdapter,
        "unixsurplus": UnixSurplusAdapter,
        "serversupply": ServerSupplyAdapter,
        "techmikeny": TechMikeNyAdapter,
    }[name]
    return cls(config, client)


def support_levels() -> dict[str, str]:
    return {name: str(entry.support) for name, entry in REGISTRY.items()}
