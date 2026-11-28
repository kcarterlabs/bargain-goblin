# bargain-goblin

Self-hosted hardware price and availability monitor. It watches retailer listings, keeps price history in PostgreSQL, and sends an [ntfy](https://ntfy.sh) notification when a listing meets your YAML-defined purchase criteria. It doesn't use an LLM or paid scraping services.

**Status:** Phase 1 (foundation) is complete. Phase 2 has started: **Micro Center** works (ship-to-home offers only; in-store-only items never qualify). **eBay** (official Browse API, seller-reputation rules) is built and fixture-tested, waiting for its production keyset. **Alta Technologies** and **SaveMyServer** (refurbished enterprise sellers on Shopify) are built on a shared Shopify adapter, **Central Computers** and **UNIXSurplus** on a sitemap + JSON-LD adapter, **ServerSupply** on its own search page, and **TechMikeNY** through its GPU collection pages. Newegg and B&H are blocked by bot protection, and Provantage isn't implemented. See [plan.md](plan.md) for the roadmap and the per-retailer findings.

## Architecture

How it is built and deployed (as of 2026-11-28). Solid arrows are data, dotted ones deployment and credentials.

```mermaid
flowchart LR
  subgraph gh["GitHub (kcarterlabs)"]
    repo["bargain-goblin repo"] -->|"push to main"| ci["Actions: lint, typecheck, test, build"]
    ci --> ghcr[("GHCR (private)<br/>bargain-goblin:&lt;sha&gt;")]
    k3srepo["k3s repo<br/>chart + values.yaml<br/>(products, retailers, imageTag)"]
  end

  subgraph k3s["K3s cluster"]
    argo["Argo CD"]
    subgraph ns["namespace bargain-goblin"]
      cm["ConfigMap<br/>config.yaml"]
      sec["Secrets<br/>-db, -ntfy, -ghcr"]
      pod["Pod: bargain-goblin serve<br/>scheduler: check 30 min,<br/>discover 6 h, prune daily<br/>/metrics :9108"]
    end
    subgraph dbns["namespace databases"]
      pg[("CNPG homelab-postgres<br/>database bargaingoblin")]
    end
    alloy["in-cluster Alloy"]
  end

  subgraph ext["Internet"]
    mc["Micro Center<br/>(works: ship-to-home only)"]
    blocked["Newegg, B&H<br/>(Cloudflare: unsupported)"]
    todo["eBay Browse API (built; needs keyset)<br/>Provantage (not written)"]
    ntfy["ntfy.sh<br/>deal topic"]
  end

  subgraph obs["Observability stacks x2 (mother-brain, Grafana-2)"]
    prom[("Prometheus")]
    loki[("Loki")]
    graf["Grafana<br/>Homelab / Bargain Goblin<br/>+ bargain-goblin-* alerts"]
  end
  hntfy["ntfy.sh<br/>homelab alerts topic"]

  k3srepo -.->|"sync"| argo
  argo -.-> cm & pod
  ghcr -.->|"pull (bargain-goblin-ghcr)"| pod
  cm --> pod
  sec -.-> pod
  pod -->|"HTTPS, polite, throttled"| mc
  pod -.-x|"skipped, reported"| blocked
  pod -->|"read/write (TLS)<br/>role bargaingoblin"| pg
  pod -->|"deal / EXCEPTIONAL alerts"| ntfy
  alloy -->|"scrape port 'metrics'"| pod
  alloy -->|"pod logs"| loki
  alloy -->|"remote_write"| prom
  prom --> graf
  loki --> graf
  pg -->|"SELECT only<br/>role grafanareader"| graf
  graf -->|"app-health alerts"| hntfy
```

One run (`check` or `discover`), from `engine.py`:

```mermaid
flowchart TD
  start(["schedule fires or one-shot CLI"]) --> lock{"Postgres advisory lock<br/>for this job?"}
  lock -->|"held by another run"| exit4(["exit 4, nothing done"])
  lock -->|"acquired"| fetch["Fetch: each retailer sequential + throttled,<br/>retailers concurrent; every adapter error<br/>becomes a classified ScrapeFailure"]
  fetch --> ident{"identity check<br/>include / exclude / brand_terms / MPN"}
  ident -->|"discover: no match"| drop["dropped, not stored"]
  ident -->|"match (check: also mismatches,<br/>flagged unverified)"| persist["persist listing + observation<br/>(failed scrapes never count as<br/>out of stock)"]
  persist --> rules["rules.evaluate: price ≤ max_price,<br/>condition, in stock, ships, seller...<br/>exceptional if ≤ exceptional_price"]
  rules --> decide["rules.decide_notification:<br/>first / newly eligible / exceptional /<br/>price drop / back in stock / repeat"]
  decide -->|"nothing new"| summary
  decide -->|"event"| claim{"claim notification row<br/>unique (listing, dedup_key)"}
  claim -->|"already claimed<br/>(overlapping run)"| summary
  claim -->|"claimed"| send["send to ntfy, retries;<br/>row marked sent or failed"]
  send --> summary["job summary: JSON log line,<br/>scrape_executions row, metrics"]
  summary --> code(["exit 0 ok · 1 partial · 2 all failed /<br/>no runnable adapter · 3 config · 5 database"])
```

## Quick start (local)

```bash
make sync
make db-up                        # Postgres on 127.0.0.1:55432
cp .env.example .env              # set NTFY_URL to your own random topic
cp config.example.yaml config.yaml
set -a; source .env; set +a
uv run bargain-goblin validate-config
uv run bargain-goblin migrate
uv run bargain-goblin test-notification   # sends a real ntfy message
uv run bargain-goblin serve               # schedules + /metrics on :9108
```

## Commands

| Command | Does |
|---|---|
| `validate-config` | Validate the YAML (env substitution, schema) and show retailer support levels |
| `migrate` | Apply database migrations (idempotent, safe to run concurrently) |
| `check [--product ID] [--retailer NAME]` | Check configured and previously discovered product pages once |
| `discover [--product ID] [--retailer NAME]` | Search retailer catalogs for new listings once |
| `prune` | Delete data past its retention (365 days for observations, 30 days for execution logs by default) |
| `test-notification` | Send a test message to the configured ntfy topic |
| `serve` | Run the configured cron schedules forever and serve Prometheus metrics |

One-shot commands print a JSON summary to stdout. Logs go to stderr as JSON (`LOG_FORMAT=text` for humans).

Exit codes: `0` ok, `1` some retailers failed, `2` everything failed or no adapter could run (finding nothing is `0`), `3` invalid config, `4` another run of the same job holds the lock, `5` database unavailable.

## Configuration

See [config.example.yaml](config.example.yaml). `${VAR}` and `${VAR:-default}` are substituted from the environment, in string values only. Unknown keys are errors. Secrets (`NTFY_URL`, database credentials) come only from the environment: `DATABASE_URL`, or `PGHOST`/`PGUSER`/`PGPASSWORD`/`PGDATABASE`.

Notification rules: a qualifying listing notifies once. It notifies again only when the price drops by `notify_on_price_drop_percent` from the last notified price, when it comes back after being out of stock, when it becomes eligible again after failing the criteria, or after `cooldown_hours`. Unknown stock, shipping, seller or identity never satisfies a rule that requires it.

## Development

```bash
make check                        # ruff, mypy --strict, pytest (what CI runs)
make test-one T=tests/test_rules.py::test_repeat_interval
make image                        # build the container
```

## Deployment

The target is the homelab K3s, deployed by Argo CD from the `k3s` repo, with the database on the existing CloudNativePG cluster and the private image `ghcr.io/kcarterlabs/bargain-goblin` built by CI (pulled with an imagePullSecret holding a `read:packages` token). The step-by-step checklist is in [plan.md](plan.md#homelab-change-checklist).
