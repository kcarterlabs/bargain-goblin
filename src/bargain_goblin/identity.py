"""Decide whether a listing really is the configured product (not an accessory, a
different memory size, an empty box...)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from bargain_goblin.config import Product

_SPACE = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^A-Z0-9]")

# Always-excluded phrases: things that show up in searches but are never the product.
DEFAULT_EXCLUDES = (
    "water block",
    "waterblock",
    "backplate",
    "box only",
    "empty box",
    "for parts",
    "riser cable",
    "bracket",
    "replacement fan",
    # Whole systems that merely contain the part (e.g. "Mini PC ... RTX 5070 Mobile").
    "mini pc",
    "desktop computer",
    "gaming pc",
    "full system",
    "laptop",
    "notebook",
    "handheld",
    "all-in-one",
    # Workstations and desktops built around the card (Central Computers, 2026-11-28: "ASUS
    # ExpertCenter Pro ET700I W7 Local AI Workstation Intel Xeon ..." matched the R9700). Not plain
    # "workstation": real cards are titled "Radeon Pro W7900 48GB ... Workstation". A GPU's title
    # never names a host CPU, so the CPU families mark a whole system.
    "ai workstation",
    "workstation pc",
    "workstation computer",
    "gaming desktop",
    "desktop pc",
    "xeon",
    "threadripper",
    # Accessories named after the card (eBay's first live run, 2026-12-08). Phrases, not "cable" or
    # "heatsink" alone: real cards are sold "with power cable" and described by their heatsink.
    "gpu power cable",
    "adapter cable",
    "cable adapter",
    "heatsink for",
    "heat sink housing",
    "excluding graphics card",
    "shroud",
    "sticker",
    "decal",
    "nvlink bridge",
)


_NEGATED = re.compile(r"\b(?:no|without|w/o)\s+(?:pcie\s+|pci-e\s+|full[- ]height\s+)?bracket\b")


def _norm_text(value: str) -> str:
    return _SPACE.sub(" ", value.casefold()).strip()


def norm_mpn(value: str) -> str:
    return _NON_ALNUM.sub("", value.upper())


@dataclass(frozen=True)
class IdentityResult:
    verified: bool
    reason: str


def check_identity(product: Product, title: str, mpn: str | None) -> IdentityResult:
    text = _norm_text(title)
    if not text:
        return IdentityResult(False, "empty title")

    # A default exclude doesn't apply when the product itself is that kind of thing
    # (monitoring a laptop must not exclude "laptop").
    own = _norm_text(" ".join([product.name, *product.match.include]))
    defaults = [p for p in DEFAULT_EXCLUDES if _norm_text(p) not in own]
    # "No bracket" / "without bracket" describes a real card sold without its PCIe bracket
    # (common for pulled data-centre GPUs), not a bracket for sale.
    excludable = _NEGATED.sub(" ", text)
    for phrase in (*defaults, *product.match.exclude):
        if _norm_text(phrase) in excludable:
            return IdentityResult(False, f"title contains excluded phrase {phrase!r}")

    wanted_mpns = {norm_mpn(m) for m in product.match.mpns}
    if wanted_mpns and mpn:
        if norm_mpn(mpn) in wanted_mpns:
            return IdentityResult(True, "manufacturer part number matches")
        return IdentityResult(False, f"part number {mpn!r} is not one of the configured MPNs")

    include = product.match.include or [product.name]
    missing = [p for p in include if _norm_text(p) not in text]
    if missing:
        return IdentityResult(False, f"title lacks {missing}")
    brands = [product.manufacturer, *product.match.brand_terms]
    if not wanted_mpns and not any(_norm_text(b) in text for b in brands):
        return IdentityResult(False, f"title lacks manufacturer or brand {brands!r}")
    return IdentityResult(True, "title matches include phrases")
