import pytest

from bargain_goblin.config import Config, Product
from bargain_goblin.identity import check_identity


@pytest.mark.parametrize(
    ("title", "ok"),
    [
        ("Intel Arc Pro B65 32GB GDDR6 Graphics Card", True),
        ("INTEL  arc pro b65 32gb workstation GPU", True),
        ("Intel Arc Pro B65 16GB Graphics Card", False),  # wrong memory size
        ("EK Water Block for Intel Arc Pro B65 32GB", False),
        ("Intel Arc Pro B65 32GB - BOX ONLY, no card", False),
        ("Intel Arc Pro B70 32GB Graphics Card", False),
        ("Backplate compatible with Intel Arc Pro B65 32GB", False),
        ("", False),
    ],
)
def test_title_matching(config: Config, title: str, ok: bool) -> None:
    assert check_identity(config.product("intel-arc-pro-b65"), title, None).verified is ok


def test_mpn_wins_when_configured(config: Config) -> None:
    p = config.product("intel-arc-pro-b70")
    p = p.model_copy(update={"match": p.match.model_copy(update={"mpns": ["31P06HB0BA"]})})
    assert check_identity(p, "Graphics card", "31p06-hb0ba").verified
    assert not check_identity(p, "Intel Arc Pro B70", "99X00").verified
    # no MPN on the listing: falls back to title phrases
    assert check_identity(p, "Intel Arc Pro B70 32GB", None).verified


def test_manufacturer_required_in_title(config: Config) -> None:
    p = config.product("amd-radeon-ai-pro-r9700")
    assert check_identity(p, "AMD Radeon AI PRO R9700 32GB", None).verified
    assert not check_identity(p, "R9700 cooler shroud by SomeBrand", None).verified


@pytest.mark.parametrize(
    ("title", "ok"),
    [
        (
            "Nvidia Tesla P40 24GB GPU AI Server Accelerator No Bracket",
            True,
        ),  # real UNIXSurplus title
        ("NVIDIA Tesla P40 24GB without PCIe bracket", True),
        ("Full height bracket for NVIDIA Tesla P40", False),  # the accessory
        ("NVIDIA Tesla P40 24GB with bracket", False),  # ambiguous: stays excluded
    ],
)
def test_no_bracket_is_a_card_not_an_accessory(title: str, ok: bool) -> None:
    from bargain_goblin.config import Product

    p = Product.model_validate(
        {
            "id": "p40",
            "name": "NVIDIA Tesla P40",
            "manufacturer": "NVIDIA",
            "match": {"include": ["Tesla P40"]},
        }
    )
    assert check_identity(p, title, None).verified is ok


@pytest.mark.parametrize(
    ("title", "ok"),
    [
        # Real Central Computers titles (2026-11-28): whole systems containing the card.
        (
            "ASUS ExpertCenter Pro ET700I W7 Local AI Workstation Intel Xeon W3-2435 R9700",
            False,
        ),
        (
            "ASUS ExpertCenter Pro ET900A X9 AI Workstation AMD Ryzen Threadripper R9700",
            False,
        ),
        (
            "MSI Infinite RS Gaming Desktop Intel Core i7-13700KF 32GB AMD Radeon AI PRO R9700",
            False,
        ),
        # The card itself, including "Workstation" as a card category.
        ("ASRock R9700 CT 32G AMD Radeon AI PRO R9700 Creator 32GB GDDR6 256-Bit", True),
        ("AMD Radeon AI Pro R9700 32GB Workstation Graphics Card", True),
    ],
)
def test_systems_built_around_the_card_are_not_the_card(title: str, ok: bool) -> None:
    from bargain_goblin.config import Product

    p = Product.model_validate(
        {
            "id": "r9700",
            "name": "AMD Radeon AI Pro R9700",
            "manufacturer": "AMD",
            "match": {"include": ["R9700"]},
        }
    )
    assert check_identity(p, title, None).verified is ok


# The 16 "deals" of eBay's first live run (2026-12-08): none was a card.
EBAY_ACCESSORIES = [
    "AMD Radeon 7900 XTX 7-Pin to Standard Dual 4-Pin PWM Fan Adapter Cable for GPUs",
    "2 x  fits GeForce RTX 3090 Sticker  Label  Decal Badge, Small 13mm x 12mm",
    "NVIDIA RTX 30 Series 3070 3080 RTX 3090 Graphics Card Cable Adapter Dual 6 PIN",
    "Dell Precision 7920 Tower NVIDIA RTX A5000 A6000 NVLink Bridge Holder PRT4H",
    "Lot 10 Dell Precision 7920T NVIDIA RTX A5000 A6000 NVLink Bridge Holder PRT4H",
    "Nvidia 030-1233-000 GPU Power Cable 8Pin EPS 8Pin PCIe RTX A5000 A6000",
    "NVIDIA Dual 8 Pin To 8 Pin GPU Power Cable For RTX A6000 P/N: 030-1633-000",
    "OPEN BOX 12\u2011Pin to 8\u2011Pin GPU Power Cable P/N 030\u20111233 For NVIDIA RTX A6000",
    "Dual 8Pin to 8Pin GPU Power Cable for NVIDIA RTX A6000 Graphics Card 10cm",
    "OTOTEC Dual 8Pin to 8Pin GPU Power Cable for NVIDIA RTX A6000, 10cm Length",
    "1 PCS Dual 8pin To 8 Pin GPU Power Cable 10cm Compatible With NVIDIA RTX A6000",
    "Dual 8pin To 8 Pin GPU Power Cable 10cm For NVIDIA RTX A6000 Graphics",
    "Nvidia RTX A6000 GPU Fan Flange Shroud Cooling Accelerator Card Black PETG",
    "Heatsink for NVIDIA RTX A6000 Graphics Card GPU Radiator NVLINK not fan",
    "Nvidia PNY RTX A6000 heat sink housing, excluding graphics card and fan",
]


@pytest.mark.parametrize("title", EBAY_ACCESSORIES)
def test_accessories_named_after_a_card_are_not_the_card(title: str) -> None:
    assert not _accessory_check(title).verified


@pytest.mark.parametrize(
    "title",
    [
        "NVIDIA RTX A6000 48GB GDDR6 Graphics Card with power cable",
        "NVIDIA RTX A6000 48GB GPU, large heatsink, tested",
    ],
)
def test_a_card_that_mentions_its_cable_is_still_the_card(title: str) -> None:
    assert _accessory_check(title).verified


def _accessory_check(title: str):  # type: ignore[no-untyped-def]
    # The product is whichever card the title names, so only the exclude list can reject it.
    for model in ("7900 XTX", "RTX 3090", "RTX A5000", "RTX A6000"):
        if model in title:
            product = Product.model_validate(
                {
                    "id": "card",
                    "name": model,
                    "manufacturer": "NVIDIA",
                    "match": {"include": [model], "brand_terms": ["Radeon", "GeForce", "RTX"]},
                }
            )
            return check_identity(product, title, None)
    raise AssertionError(title)
