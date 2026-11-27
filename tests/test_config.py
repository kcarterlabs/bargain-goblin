from decimal import Decimal

import pytest

from bargain_goblin.config import ConfigError, parse_config, substitute_env

MINIMAL = """
products:
  - id: thing
    name: Thing
    manufacturer: Acme
"""


def test_example_config_is_valid(config) -> None:
    assert [p.id for p in config.products] == [
        "intel-arc-pro-b65",
        "intel-arc-pro-b70",
        "amd-radeon-ai-pro-r9700",
    ]
    assert config.enabled_retailers() == ["microcenter", "provantage"]
    assert str(config.notifications.ntfy.url) == "https://ntfy.example/deals-test"


def test_yaml_float_prices_become_exact_decimals() -> None:
    cfg = parse_config(MINIMAL + "    purchase:\n      max_price: 999.99\n", {})
    assert cfg.products[0].purchase.max_price == Decimal("999.99")
    assert isinstance(cfg.products[0].purchase.max_price, Decimal)


def test_env_substitution_and_default() -> None:
    assert substitute_env("a ${X} b ${Y:-dflt}", {"X": "1"}) == "a 1 b dflt"


def test_missing_env_var_is_named() -> None:
    with pytest.raises(ConfigError, match="NTFY_URL"):
        substitute_env("url: ${NTFY_URL}", {})


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("bogus_key: 1\n", "bogus_key"),
        ("retailers:\n  amazon:\n    enabled: true\n", "unknown retailer"),
        ("schedules:\n  price_check: 'every half hour'\n", "cron"),
        ("settings:\n  timezone: Mars/Olympus\n", "timezone"),
        ("settings:\n  currency: EUR\n", "USD"),
    ],
)
def test_invalid_config_gives_located_error(snippet: str, expected: str) -> None:
    with pytest.raises(ConfigError) as info:
        parse_config(MINIMAL + snippet, {})
    assert expected in str(info.value)


def test_duplicate_product_ids_rejected() -> None:
    text = MINIMAL + "  - id: thing\n    name: Again\n    manufacturer: Acme\n"
    with pytest.raises(ConfigError, match="duplicate product"):
        parse_config(text, {})


def test_bad_product_id_rejected() -> None:
    with pytest.raises(ConfigError, match=r"products\.0\.id"):
        parse_config(MINIMAL.replace("id: thing", "id: Bad Id"), {})


def test_not_a_mapping() -> None:
    with pytest.raises(ConfigError, match="mapping"):
        parse_config("- just\n- a list\n", {})
