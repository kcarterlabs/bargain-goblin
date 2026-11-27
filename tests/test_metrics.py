from prometheus_client import REGISTRY

from bargain_goblin import metrics


def _value(name: str, labels: dict[str, str]) -> float | None:
    return REGISTRY.get_sample_value(name, labels)


def test_init_series_creates_counters_at_zero() -> None:
    """increase() can't see a series' first step, so alerting counters must exist at 0.
    (The registry is process-wide: other tests may have counted, so only presence is
    checked for the unlabelled-by-retailer ones.)"""
    metrics.init_series(["only-in-this-test"])
    r = {"retailer": "only-in-this-test"}
    assert _value("bargain_goblin_scrapes_total", {**r, "result": "error"}) == 0
    assert _value("bargain_goblin_scrape_errors_total", {**r, "kind": "access_denied"}) == 0
    assert (
        _value("bargain_goblin_notifications_total", {"kind": "deal", "result": "failed"})
        is not None
    )
    assert _value("bargain_goblin_runs_total", {"job": "check", "result": "failed"}) is not None
