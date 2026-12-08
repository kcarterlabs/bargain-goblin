# Project: bargain-goblin, a self-hosted hardware price monitor

## Objective

Build a deterministic, self-hosted hardware price and availability monitor in Python. It watches several online retailers, keeps a history of prices and stock, and sends an ntfy notification when a listing meets the purchasing criteria in YAML.

It must not depend on an LLM, a paid scraping service or any external AI API.

It is a reusable service, not a GPU-specific script. It runs in the homelab K3s cluster, deployed by Argo CD.

## How it fits the homelab

| Need | What exists | How bargain-goblin uses it |
|---|---|---|
| Runtime | K3s (servers + an agent), Argo CD app-of-apps in `~/Code/k3s/kubernetes/apps` | One single-replica Deployment in namespace `bargain-goblin`, from a local chart in the k3s repo |
| Image | No node-wide registry credentials on K3s; the org doesn't allow public GHCR packages | Private image `ghcr.io/kcarterlabs/bargain-goblin`, built by GitHub Actions, pulled with an imagePullSecret (`bargain-goblin-ghcr`, a vaulted read:packages PAT); deploys pin the commit SHA tag |
| Database | CloudNativePG `homelab-postgres` (ns `databases`, Postgres 18), passwords vaulted in the k3s repo | Database and role `bargaingoblin` (no `_`/`-`: it ends up in a Secret name and a vault variable) on `homelab-postgres-rw.databases.svc:5432` |
| Secrets | Ansible Vault in `k3s/ansible/inventory/group_vars/k3s.yml`, written to Secrets by `make argocd`; `kubernetes/` is secret-free | DB password, ntfy URL and eBay API credentials arrive as Secrets in `bargain-goblin`, exposed as env vars |
| Metrics | In-cluster Alloy DaemonSet scrapes Running pods with a container port named `metrics`, remote-writes to the monitoring stacks (addresses in the k3s repo). No Pushgateway | The long-running pod serves `/metrics` on a port named `metrics` |
| Logs | Alloy ships all container stdout to Loki on both stacks | JSON logs to stdout |
| Dashboards/alerts | `~/Code/grafana`: dashboards as JSON, Grafana-managed alerting to ntfy.sh | Dashboard JSON + alert rules for app health added there |
| Deal alerts | ntfy.sh (public) already works for homelab alerts | A separate, random ntfy.sh topic just for deals |
| Orchestration | Kestra is not deployed (TODO.md) | Optional later: Kestra can call the one-shot CLI. Never required |
| Access | Remote access is handled outside this app | Nothing needed: the app has no inbound UI |

There is no in-cluster ingress (edge Traefik VMs handle HTTP) and the app does not need one. Cluster nodes don't resolve LAN names; the app only talks to in-cluster services and the public internet.

## Technology stack

- Python 3.12, uv (locked in `uv.lock`), hatchling, src layout
- httpx for HTTP (async)
- BeautifulSoup (lxml) for HTML; `extruct`-style JSON-LD parsing done by hand
- Playwright only if a retailer cannot be read any other permitted way (not in the base image unless needed)
- Pydantic v2 for configuration and data validation
- PostgreSQL (CNPG in prod, Docker Compose for dev) via SQLAlchemy 2.0 + psycopg 3, Alembic migrations
- click for the CLI, croniter for schedules
- prometheus-client for metrics
- pytest, ruff, mypy (strict)
- Docker (multi-stage, non-root), Helm chart in the k3s repo, Grafana dashboard JSON in the grafana repo

Pin every dependency.

## Architecture

One modular Python application in one container. No microservices: at this scale (a handful of products, four retailers, runs every 30 minutes) splitting scraper, rules and notifier into services would add network hops, deployments and failure modes without any benefit. The modules below keep clean boundaries, so splitting later stays possible.

1. Configuration loader (YAML + `${ENV}` substitution + Pydantic validation)
2. Retailer adapter registry
3. Async scraping engine (bounded concurrency, per-retailer throttling)
4. Product normalization and identity matching
5. Persistence layer (SQLAlchemy, Alembic)
6. Purchasing rules engine (pure functions, no I/O)
7. Notification dispatcher (ntfy now; pluggable)
8. Observability (JSON logs, Prometheus metrics)
9. CLI entry point, including the long-running `serve` command

The sketch below is the original design. The README's "Architecture" section has the as-built diagrams
(deployment and one run), including what this one predates: the private GHCR image, the read-only
`grafanareader` role, Argo CD, and which retailers actually work.

```mermaid
flowchart LR
  cfg[config.yaml<br/>ConfigMap] --> cli[bargain-goblin CLI]
  cli -->|serve: cron schedules| engine[Scraping engine]
  cli -->|check / discover| engine
  engine --> reg[Adapter registry]
  reg --> ne[Newegg] & bh[B&H] & mc[Micro Center] & pv[Provantage]
  engine --> norm[Normalize + identity match]
  norm --> db[(CNPG Postgres<br/>bargain_goblin)]
  norm --> rules[Rules engine]
  rules --> dedup[Dedup via notifications table]
  dedup --> ntfy[ntfy.sh deals topic]
  cli -->|/metrics port 'metrics'| alloy[k3s Alloy] --> prom[Prometheus x2]
  cli -->|stdout JSON| loki[Loki x2]
  db --> graf[Grafana price history]
  prom --> graf
```

### Execution model

`bargain-goblin serve` is the production entry point. It runs the configured schedules (`price_check`, `product_discovery`, `prune`) in-process with croniter, and serves `/metrics` and `/healthz` on one port. This keeps metrics scrapeable by the existing Alloy without a Pushgateway.

Every run (scheduled or one-shot) takes a Postgres advisory lock per job type, so a manual `check`, a future Kestra run and the scheduler can never overlap. A run that can't get the lock exits with a distinct code and does nothing.

The one-shot commands stay for troubleshooting and external orchestration:

```bash
bargain-goblin check
bargain-goblin check --product intel-arc-pro-b65
bargain-goblin check --retailer newegg
bargain-goblin discover
bargain-goblin validate-config
bargain-goblin migrate
bargain-goblin prune
bargain-goblin test-notification
bargain-goblin serve
```

Exit codes: `0` success, `1` some retailers failed (others succeeded), `2` all failed or nothing could run (no runnable adapter for the selection; a run whose adapters found nothing, or had no listings to check yet, is `0` with a `note`), `3` invalid configuration, `4` lock held by another run, `5` database unavailable. Each one-shot run prints a JSON summary to stdout.

## Retailer adapters

Initially:

- Newegg
- B&H Photo Video
- Micro Center
- Provantage
- eBay, through the official Browse API, new condition and Buy It Now only (added 2026-11-27)

Amazon is not planned. Scraping it breaks Amazon's Conditions of Use, and its official Product Advertising API needs an Amazon Associates account with ongoing referral sales, which the user doesn't have.

Each retailer has an independent adapter implementing a shared interface, and declares a support level: `supported` (live-verified), `fixture-tested` (parses saved pages, not yet verified live), `degraded` (works partially, e.g. no discovery) or `unsupported`. Unsupported adapters are registered but skipped with a clear log line and metric, never simulated.

Extraction preference:

1. Official, authorized retailer APIs
2. JSON-LD / schema.org product metadata
3. Embedded structured app data
4. HTML parsing with CSS selectors
5. Playwright rendering

Inspect the real retailer sites before writing selectors. Don't invent endpoints or assume structured data exists.

Respect each retailer's terms of service, robots.txt, rate limits and access controls. Never bypass CAPTCHAs or bot protection. If a retailer can't be monitored by permitted means, mark it unsupported or degraded and record why under "Known limitations".

Note that the cluster's egress IP is the home connection; a site's behaviour from there can differ from a laptop elsewhere.

### eBay adapter

**Built 2026-11-28, fixture-tested** (`adapters/ebay.py`, synthetic fixtures in `tests/fixtures/ebay` until the
first live call). Checked against eBay's published Browse OpenAPI contract (v1.20.4), the Buy API filter
reference and the condition-ID table; eBay's method pages refused automated fetches.

- **Auth:** OAuth client-credentials application token from `https://api.ebay.com/identity/v1/oauth2/token`
  (scope `https://api.ebay.com/oauth/api_scope`), in memory, renewed 5 minutes before `expires_in`; one
  retry with a fresh token on a 401. `EBAY_CLIENT_ID`/`EBAY_CLIENT_SECRET` from Secret `bargain-goblin-ebay`
  (optional: without it eBay is skipped and reported).
- **First live run (2026-12-08):** all 16 qualifying "deals" were accessories (cheapest-first search). Fixed with
  `category_ids=27386` (graphics cards), a price floor of a quarter of `max_price`, and accessory phrases in
  `identity.py`. Shipping cost and seller feedback came through on every listing.
- **Offer candidates (2026-12-08):** `offer_within_percent` (eBay: 20) alerts once on a listing that takes Best
  Offer, is priced above `max_price` by no more than that, and passes every other rule. Its own search
  (`buyingOptions:{BEST_OFFER}`), stored as `price_observations.offer_candidate`.
- **Search drives both jobs:** one `item_summary/search` per product (`q` = product name, `sort=price`,
  `limit=50`, filter `buyingOptions:{FIXED_PRICE},deliveryCountry:US,conditionIds:{...},price:[..max_price],
  priceCurrency:USD`), cached 5 minutes. `check` answers every tracked listing still in those results from
  the cache, so it costs about one call per product (~770/day at 16 products). **Batch `getItems` is a
  limited release for select partners**, which is why checks don't re-fetch every listing.
- **Fallback:** a tracked listing missing from the results (price above max_price, or ended) is fetched
  with `item/get_item_by_legacy_id`; an ended one (`itemEndDate` past, or 404) is `removed` and not fetched
  again by that process.
- **Mapping:** conditionId 1000 → new, 1500 → open_box, 2000/2010/2020/2030/2500 → refurbished,
  3000–6000 → used; 1750 (new with defects) and 7000 (for parts) → unknown, never qualifying. A search hit
  is in stock and ships (the filters say so); a single-item fetch uses `estimatedAvailabilities`. Shipping
  cost is the cheapest FIXED US option; CALCULATED stays unknown. Auction-only listings are availability
  unknown.
- **Seller reputation** (`Retailer.min_seller_feedback_score` 100, `min_seller_feedback_percent` 98.5);
  unknown feedback fails. **Seller usernames are never stored** (`seller` is always null for eBay; only the
  feedback numbers are, in `price_observations.seller_feedback_*`): the keyset is opted out of
  Marketplace Account Deletion notifications as "Not persisting eBay data", which eBay requires
  (subscribe or opt out) before a production keyset is activated.
- **Conditions (2026-11-28):** new, refurbished and open box for every product; `used` as well for the
  RTX 3090, A5000, A6000 and 2080 Ti 22GB only.
- **Unverified until live:** the daily call quota (the call-limits page wasn't readable), what
  `get_item_by_legacy_id` returns for an ended listing, and whether search results carry
  `shippingOptions` without an `X-EBAY-C-ENDUSERCTX` header (calculated shipping needs it).
- **Terms:** review the eBay API License Agreement's rules on storing and displaying data before relying
  on long price history. This is a private, single-user tool.

## Product discovery

Two monitoring modes:

- **Direct URL monitoring:** explicitly configured product pages.
- **Product discovery:** search retailer catalogs for products matching configured criteria.

Validate identity with manufacturer part numbers, model numbers, titles and other identifiers. Avoid false matches on accessories, incompatible variants, empty boxes and unrelated products. Discovery and direct checks run on separate schedules.

## Configuration as code

Products, purchasing criteria, retailer settings, schedules and notification rules are all YAML. In K3s the file is a ConfigMap rendered from the chart's values; locally it's `config.yaml`.

```yaml
settings:
  timezone: America/Los_Angeles
  currency: USD
  destination_zip: ${DESTINATION_ZIP}
  request_timeout_seconds: 30
  max_concurrent_requests: 4
  max_concurrent_browsers: 1
  stale_after_hours: 6

schedules:
  price_check: "*/30 * * * *"
  product_discovery: "0 */6 * * *"
  prune: "15 3 * * *"

retention:
  observations_days: 365
  executions_days: 30

products:
  - id: intel-arc-pro-b65
    name: Intel Arc Pro B65
    manufacturer: Intel
    match:
      include: ["Arc Pro B65", "32GB"]
      exclude: ["water block", "box only"]
    urls: []            # direct product pages, optional
    purchase:
      max_price: 1000
      condition: [new]
      require_in_stock: true
      require_shipping: true

retailers:
  newegg:
    enabled: true
    allow_marketplace: false
  bhphoto:
    enabled: true
  microcenter:
    enabled: true
    allow_pickup_only: false
  provantage:
    enabled: true
  ebay:
    enabled: true
    allow_marketplace: true          # every eBay listing is a third-party seller
    marketplace_id: EBAY_US
    conditions: [new]                # eBay "New" only; "New other"/open box excluded
    buying_options: [FIXED_PRICE]    # Buy It Now only, no auctions
    min_seller_feedback_score: 100
    min_seller_feedback_percent: 98.5
    client_id: ${EBAY_CLIENT_ID}
    client_secret: ${EBAY_CLIENT_SECRET}

notifications:
  cooldown_hours: 24
  notify_on_target_price: true
  notify_on_restock: false
  notify_on_new_listing: false
  notify_on_price_drop_percent: 10
  ntfy:
    url: ${NTFY_URL}
    priority: high
```

These thresholds are initial configuration, not hard-coded logic.

Environment variable substitution, schema validation (unknown keys are errors) and descriptive errors are required. Secrets (`DATABASE_URL` parts, `NTFY_URL`) come only from env vars backed by Kubernetes Secrets, never from git.

## Normalized data model

Each adapter returns an observation with:

- Product identifier, title, manufacturer, manufacturer part number
- Retailer, seller, product URL, retailer SKU
- Condition
- Current price, list price, currency
- Shipping cost and total delivered price before tax, if known
- Inventory status
- Shipping availability, in-store pickup availability
- Observation timestamp
- Extraction strategy and status

Money is `Decimal` (`NUMERIC(12,2)` in Postgres). No floats anywhere in purchasing decisions.

Availability: in stock, out of stock, backordered, preorder, unknown. Shipping: available, unavailable, unknown.

A failed scrape is never "out of stock". Unknown shipping is never "ships".

## Database design

PostgreSQL with Alembic migrations. In production this is the `bargaingoblin` database on the existing CNPG cluster; locally, Docker Compose Postgres.

Tables: products, retailers, listings, price_observations, scrape_executions, notifications.

Keep every price observation (append-only). Add sensible indexes and uniqueness constraints. Writes are transactional; overlapping runs are prevented by advisory locks and the notifications table's unique dedup key.

Retention is configurable: 365 days for observations, 30 days for execution details by default (`prune`).

Grafana reads price history with a separate read-only role (see Observability).

## Purchasing rules engine

Evaluate observations deterministically against the criteria. Support:

- Maximum price, maximum delivered price
- Minimum percentage reduction
- In-stock and shipping requirements
- Accepted conditions
- Retailer and seller allowlists
- Marketplace and pickup-only exclusions
- Seller reputation minimums (eBay feedback score and positive percentage). Unknown feedback fails the rule.

Evaluation is strict: unknown availability, identity, seller or shipping fails any rule that requires it to be verified.

The engine and dedup decisions are pure functions, testable without scrapers or network.

## Notifications

Pluggable notifier interface. Implemented now: **ntfy** (ntfy.sh). The topic URL is a secret (`NTFY_URL`) and is a dedicated deals topic, separate from the homelab alert topic Grafana uses, so deals and outages can have different phone notification settings. Discord and generic webhooks are possible later additions, not part of the first release.

Each notification includes product name, retailer and seller, current price, previous observed price, target price, shipping availability and cost, the product URL (as the ntfy `Click` action) and the observation time.

Deduplication is persistent. An unchanged qualifying listing is not re-sent every run. A notification fires again when:

- the price drops by the configured amount,
- the item goes out of stock and comes back,
- a listing becomes eligible after failing the criteria,
- the configured repeat interval (`cooldown_hours`) expires.

Delivery retries (exponential backoff with jitter, bounded) and their status are stored. Overlapping runs can't send duplicates.

`test-notification` sends a real message to the configured topic.

## Reliability

- Configurable HTTP timeouts
- Per-retailer throttling and bounded concurrency
- Exponential backoff with jitter, honouring `Retry-After`, limited retries
- Graceful shutdown on SIGTERM (finish or abandon the current run cleanly; Kubernetes sends SIGTERM on rollout)
- Each retailer fails independently; one failing never fails the run
- Stale observation detection (`stale_after_hours`)
- Structured error classification: network, rate limited, access denied, invalid response, parser failure, identity mismatch, unknown availability, removed listing

Keep enough diagnostics to debug extraction failures, never secrets.

## Observability

Structured JSON logs to stdout with execution ID, product ID and retailer. Alloy ships them to Loki.

Prometheus metrics on the `metrics` port (low-cardinality labels: `retailer`, `job`, `result`; never product URL or price):

- Scrape executions, duration, successes and failures
- Parser failures, rate-limited requests
- Last successful scrape timestamp per retailer
- Discovered listings, qualifying listings
- Notifications sent, delivery failures

The pod is long-running so the existing Alloy scrape picks these up. kube-state-metrics already reports pod restarts.

Grafana (in `~/Code/grafana`):

- A dashboard `homelab-bargain-goblin` with operational panels (Prometheus) and price panels (Postgres): price trends by product and retailer, lowest available price, current vs target, availability, shipping, price changes, scrape success rates, run duration, stale observations, notification history.
- A `grafana-postgresql-datasource` on the primary Grafana only (the second stack stays independent of the cluster), connecting to the Postgres LAN address (see the k3s repo) with a read-only role.
- Alert rules (to the existing homelab ntfy contact point) for: app not scraped / down, a retailer failing for hours, no successful run in 2 hours.

## Testing

Automated tests cover:

- Configuration validation and env substitution
- Retailer parsing from sanitized local fixtures (one regression set per retailer)
- Identity matching
- Money, availability and shipping normalization
- Purchasing rules and unknown-value handling
- Notification dedup and retries
- Database persistence (against the Compose Postgres; skipped with a message if not running)
- Partial retailer failures

Default tests never touch live retailer sites. Opt-in live tests (`pytest -m live`) validate adapters by hand.

## Deployment

In this repo:

- Multi-stage Dockerfile, non-root user, no extra capabilities
- `docker-compose.yml` with local Postgres for development
- `.env.example`, `config.example.yaml`
- Makefile
- GitHub Actions: lint, typecheck, test; on `main`, build and push `ghcr.io/kcarterlabs/bargain-goblin:<sha>` and `:latest`

In `~/Code/k3s` (the user applies these):

- `kubernetes/workloads/bargain-goblin/`: local Helm chart with the Deployment (1 replica, `strategy: Recreate`), ConfigMap, Service-less metrics port, resource requests and limits, `runAsNonRoot`, read-only root filesystem, dropped capabilities, and a preference for the server nodes over the agent.
- `kubernetes/apps/templates/bargain-goblin.yaml`: Argo Application, wave 3 (after `homelab-postgres`), namespace `bargain-goblin`, `CreateNamespace=true`, image tag pinned in `apps/values.yaml`.
- An init container (or startup step) running `bargain-goblin migrate` before `serve`.

Playwright, if a retailer ever needs it, means a bigger image and Chromium sandbox requirements; document them before adding.

## Homelab change checklist

The user runs these against the real repos/hosts:

1. `github/config.yaml`: add the `bargain-goblin` repo (public repo, no secrets in it; the GHCR package stays private, decided 2026-11-27 because the org disallows public packages).
2. **Done and deployed (2026-11-27, k3s 83af6bb; the GHCR package is private, pulled with `bargain-goblin-ghcr`):** `bargaingoblin` in `homelabPostgres.databases`; the chart `kubernetes/workloads/bargain-goblin` (products/retailers in its `values.yaml`); the Application `apps/templates/bargain-goblin.yaml` behind `bargainGoblin.enabled` (off) and `bargainGoblin.imageTag`; `argocd.yml` writing `bargain-goblin-db` and `bargain-goblin-ntfy` while it's enabled; `make secrets` generating `bargain_goblin_ntfy_url`; `make validate` and the test harness updated.
3. k3s, to turn it on: once CI has pushed the image, set `bargainGoblin.enabled: true` and `imageTag: <sha>`, create a classic PAT with only `read:packages` (ideally on a bot account), run `make secrets` (vaults `postgres_bargaingoblin_password`, prints the new ntfy topic to subscribe to, and asks for the GHCR login and PAT, checking it can read the package before vaulting it) and `make argocd`, then push. Later, for eBay: vault `bargain_goblin_ebay_client_id` and `bargain_goblin_ebay_client_secret`. These come from a production keyset created at developer.ebay.com, which needs a free eBay developer account.
4. k3s `argocd.yml`: write Secrets `bargain-goblin-db` (the `bargaingoblin` role's password), `bargain-goblin-ntfy` and later `bargain-goblin-ebay` into namespace `bargain-goblin`; `make argocd`.
5. k3s: add the chart and the Application, `make validate`, push.
6. grafana: **Prometheus part written 2026-11-27 (uncommitted):** `dashboards/bargain-goblin.json` and five `bargain-goblin-*` rules with expression tests; `make validate` passes. Deploy it after an image with the 2026-11-27 engine fix is running, or `bargain-goblin-check-stale` fires (the old image calls a check with no listings a failure). The Postgres datasource for price history (the `grafanareader` role in k3s `readerRoles`, the app's startup grant, the `Bargain Goblin DB` datasource and a Prices row) was written the same day.
7. TODO.md: track it.

## Documentation

README covering architecture, local development, configuration reference, Compose and K3s deployment, CNPG integration, Kestra (optional), Grafana integration, adding a retailer adapter, adding a product, troubleshooting scraper failures, testing, and known limitations per retailer. Include the Mermaid diagram.

## Implementation phases

**Phase 1: Foundation.** Project structure, configuration schema, data models, database schema and migrations, rules engine, ntfy notifier, CLI framework, tests. Inspect the four retailer sites (read-only) and record feasibility below.

**Phase 2: Scraping.** Micro Center adapter done 2026-11-27 (JSON-LD + buying panel, shared `PoliteFetcher`, fixtures in `tests/fixtures/microcenter`). eBay (Browse API) built 2026-11-28, fixture-tested, waiting for the production keyset. Regression fixtures are sanitized API responses and pages (`scripts/make_fixture.py`). Seller-reputation rules for eBay.

**Phase 3: Purchasing pipeline.** Wire rules, dedup and notifications into `check`/`discover`; retries; partial-failure handling.

**Phase 4: Deployment.** Dockerfile, CI image build, k3s chart and Application, database and secrets.

**Phase 5: Observability.** Metrics, Grafana dashboard, datasource, alert rules, docs.

## Acceptance criteria

1. A new product can be added entirely through YAML.
2. Supported retailers are checked without manual interaction.
3. Historical price and availability observations are in Postgres.
4. A qualifying, shippable listing produces an ntfy notification.
5. Pickup-only listings do not qualify when shipping is required.
6. Unchanged listings do not produce duplicate notifications.
7. One retailer failing doesn't stop the others.
8. It runs under Docker Compose and in K3s via Argo CD.
9. Kestra (or any scheduler) can invoke it with meaningful exit codes, but nothing requires Kestra.
10. Tests pass without touching live retailer sites.
11. Unsupported retailer capabilities are documented, not simulated.

## Known limitations

From the Phase 1 inspection on 2026-11-27: a handful of plain HTTP requests with an honest
User-Agent (`bargain-goblin/0.1`), made from the user's remote network, not
the home egress IP. Retest from inside the cluster before relying on these results.

| Retailer | robots.txt (`User-agent: *`) | Plain HTTP result | Planned status |
|---|---|---|---|
| Newegg | Product pages and search (`/p/pl?d=`) allowed | **403 Cloudflare challenge** ("Just a moment...") on search | **Unsupported** unless a cluster retest gets real pages. No public product API. Not bypassing the challenge. |
| B&H | Product pages allowed; search (`*c/search*`, `*/search?q*`), `?page=`, `?sort=` disallowed | **403 Cloudflare challenge** on a category page | **Unsupported** for the same reason. If a retest passes: direct URLs only. Discovery would need category pages, since search is disallowed. |
| Micro Center | Nearly everything allowed | 200. Product pages have schema.org `Product` JSON-LD and a buying panel that says whether the item ships | **Implemented (fixture-tested), live check passed 2026-11-27** from the remote network. **Shippable items only** (the owner has no store nearby): no store cookie is sent, so pages show the web offer. Graphics cards are typically "BUY IN STORE" (`.shippingOption.deactivated`, no JSON-LD price, `OutOfStock`), which is parsed as shipping unavailable and never qualifies. Search tiles show a placeholder price (9999.99) for in-store items, so discovery fetches the product page of each identity-matched tile instead of trusting tiles. Shipping cost isn't shown without a cart, so delivered-price rules can't pass. None of the three target GPUs was listed on 2026-11-27. |
| eBay | n/a (official API) | Not called yet, since it needs developer credentials | **Planned for Phase 2 (API).** New condition and Buy It Now only, with seller feedback minimums. Fixture-tested until verified with real credentials. |
| Amazon | n/a | Not attempted | **Not planned.** Scraping breaks Amazon's Conditions of Use; the Product Advertising API needs an Associates account the user doesn't have. Keepa or similar paid data services are excluded by the no-paid-services rule. |
| Provantage | Product pages allowed; `search.dll` / `searchsvcs` disallowed | Not fetched. The robots.txt disallows `ClaudeBot`/`anthropic-ai`, so the inspecting agent didn't fetch pages | **Direct URLs only** (no discovery: search is disallowed). Product-page structure is still uninspected; the user or the app (`User-agent: *` rules) has to check it. |

**Shopify adapter (2026-11-28).** One predictive-search query per product (`/search/suggest.json`,
10 results max) serves discover and check, cached 10 minutes; a tracked listing missing from the results
is `unknown_availability`, never out of stock. Each variant is its own listing ("<product> - <variant>").
$0.00 is a quote request, so the price is unknown. Condition comes from explicit title words, else the
store's `default_condition`, else unknown; shipping is available only for a store marked `online_only`.
Both are owner declarations per retailer in the config, not guesses. Both stores rate-limit quickly
(Alta answered 429 after about six requests in a few minutes), so keep `min_request_interval_seconds`
high. A new Shopify store is one REGISTRY entry plus a `KNOWN_RETAILERS` name.

**Sitemap + JSON-LD adapter (2026-11-28)** for stores whose search pages are disallowed. Discovery: the
product sitemap (fetched at most once a day; a sitemap index is followed to its product sitemaps) is
filtered to URLs whose slug contains every include phrase with punctuation removed, then up to 8 candidate
pages are fetched and identity-matched on their real titles; a 429 or access-denied stops the run for that
store. Check: the listing's page. Price and availability from JSON-LD; condition and shipping per store.
Identity: "no bracket"/"without bracket" no longer trips the default "bracket" exclude (pulled
data-centre GPUs are sold that way).

**Second survey, 2026-11-28** (the user's list of 18 sources). One request per site with the app's
user agent, from the home network; nothing retried after a refusal.

| Retailer | robots.txt | Plain HTTP result | Planned status |
|---|---|---|---|
| ShopBLT | — | **Cloudflare challenge** even on `/robots.txt` | **Unsupported** (no bypass) |
| Connection | — | **Access Denied** on `/robots.txt` | **Unsupported** |
| CDW | `/search/` disallowed; product sitemap index published | **Akamai HTTP 429 on the first request** (the sitemap) | **Unsupported** for now; bot management on first contact |
| Central Computers (Magento) | `ClaudeBot` explicitly allowed; `/catalogsearch/` disallowed for `*`; `sitemap_product.xml` (16 MB) | Cloudflare, no challenge. Product page JSON-LD has a full `Offer` (price, USD, availability) | **Built 2026-11-28** (`adapters/sitemap.py`): sitemap discovery + JSON-LD; owner declared `ships_to_home` and `default_condition: new` |
| UNIXSurplus (BigCommerce) | AI crawlers incl. `ClaudeBot` get `Crawl-delay: 10`; `/search.php` disallowed; product sitemap via `xmlsitemap.php` | Product page JSON-LD `Offer` with price, availability and `itemCondition` | **Built 2026-11-28** (`adapters/sitemap.py`): one 460-URL product sitemap; JSON-LD `itemCondition` is the platform default ("New" on a refurbished P40), so condition and shipping come from the page's details block |
| Alta Technologies (Shopify) | Standard Shopify rules; `/products.json` not disallowed | `/products.json` and `/search/suggest.json` work; GPUs are often **variants** of a generic product; ~1/3 of items are $0.00 (quote); `/products/<handle>.json` → **429** on first request | **Built 2026-11-28** (`adapters/shopify.py`, predictive search only) |
| SaveMyServer (Shopify) | Same | `/products.json` and `/search/suggest.json` work (no variant detail); `/products/<handle>.json` → **429** on first request; mostly whole servers | **Built 2026-11-28** (same adapter) |
| TechMikeNY (Shopify) | `/search` disallowed | `/products.json` **404** (disabled) | **Built 2026-11-28** (`adapters/techmikeny.py`): headless Shopify (Hydrogen); 236 product sitemaps (~59k products), so discovery reads the two GPU collection pages instead; product pages carry the page's Product plus related ones (the `<h1>` match wins); owner declared `online_only`, `default_condition: used` |
| ServerSupply | Nothing disallowed | Search `/products/part_search/query_parts.asp?q=` answers (HTML, "2 items" for RTX A5000) | **Built 2026-11-28** (`adapters/serversupply.py`): search tiles → product pages; JSON-LD price/MPN/US shipping, but **its `InStock` is not trusted** (an A5000 marked InStock reads "Availability : Call (eta 1-2 Weeks)"), so availability and condition come from the page text; "Spare" stays unknown |
| IT Creations | `ClaudeBot` explicitly allowed; `/search` disallowed | GPU pages are **"Request a Quote"**: JSON-LD `Product` without an offer | **Unsupported: no listed prices** |
| The Server Store | **`Disallow: /` for `ClaudeBot`/`anthropic-ai`** | Not fetched | Like Provantage: the agent can't inspect it; direct URLs only if the user checks it |
| STSI (Stevenson Technical Services) | — | Homepage: "Online Storefronts" | **Covered by eBay** (store `stevensontechnicalservices`); also Newegg, Amazon, Walmart storefronts |
| Orange Computers | — | `orangecomputers.com` didn't resolve | Need the right domain |
| Server Depot US | — | `serverdepot.us` didn't resolve | Need the right domain |

Decisions needed from the user before Phase 2:

- Newegg and B&H block non-browser clients with a Cloudflare challenge. Getting through would mean a headless browser (Playwright) solving the challenge. The spec forbids bypassing access controls, so the default is to mark both unsupported. The alternative is to retest from the home IP and accept whatever is allowed there.
- Retailer selection (decided 2026-11-27): add eBay via its API, new only. No Amazon. Other API-based retailers (for example Best Buy's developer API, which needs a free key) remain options.

## Agent instructions

Favor simple, maintainable, production-quality code. Make reasonable decisions and record significant trade-offs here.

Run ruff, mypy and pytest before calling anything done.

Never claim a retailer integration works unless it was validated. Distinguish fixture-tested from live-verified adapters. No placeholder code described as functional.
