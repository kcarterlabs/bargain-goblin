import pytest

from bargain_goblin.config import Config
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
