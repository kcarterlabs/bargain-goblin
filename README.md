# bargain-goblin

Self-hosted hardware price and availability monitor. It watches retailer listings, keeps price history in PostgreSQL, and sends an [ntfy](https://ntfy.sh) notification when a listing meets your YAML-defined purchase criteria. It doesn't use an LLM or paid scraping services.

**Status:** Phase 1 (foundation) is complete. Phase 2 has started: **Micro Center** works (ship-to-home offers only; in-store-only items never qualify). Newegg and B&H are blocked by bot protection, Provantage isn't implemented, and eBay (official API) is next. See [plan.md](plan.md) for the roadmap and the per-retailer findings.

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
