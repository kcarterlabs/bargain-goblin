"""Prometheus metrics. Labels are bounded: retailer (4), job (3), result/kind (small enums).
Never label by product URL, title or price."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

PREFIX = "bargain_goblin"

RUNS = Counter(f"{PREFIX}_runs", "Job executions", ["job", "result"])
RUN_DURATION = Histogram(
    f"{PREFIX}_run_duration_seconds",
    "Job execution duration",
    ["job"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200),
)
SCRAPES = Counter(f"{PREFIX}_scrapes", "Page fetches by outcome", ["retailer", "result"])
RATE_LIMITED = Counter(
    f"{PREFIX}_rate_limited_requests", "HTTP 429 responses received", ["retailer"]
)
SCRAPE_ERRORS = Counter(f"{PREFIX}_scrape_errors", "Scrape failures by kind", ["retailer", "kind"])
LAST_SUCCESS = Gauge(
    f"{PREFIX}_retailer_last_success_timestamp_seconds",
    "Unix time of the last successful scrape per retailer",
    ["retailer"],
)
RETAILER_SKIPPED = Gauge(
    f"{PREFIX}_retailer_skipped",
    "1 when an enabled retailer is skipped because its adapter cannot run",
    ["retailer"],
)
LISTINGS_DISCOVERED = Counter(
    f"{PREFIX}_listings_discovered", "Listings returned by discovery", ["retailer"]
)
QUALIFYING = Gauge(
    f"{PREFIX}_qualifying_listings", "Listings meeting purchase criteria in the last check"
)
NOTIFICATIONS = Counter(
    f"{PREFIX}_notifications", "Notification deliveries by outcome", ["kind", "result"]
)
LAST_RUN_SUCCESS = Gauge(
    f"{PREFIX}_last_run_success_timestamp_seconds",
    "Unix time of the last run that finished without total failure",
    ["job"],
)
