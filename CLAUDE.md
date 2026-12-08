# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`bargain-goblin`: a self-hosted hardware price/availability monitor that alerts on deals through ntfy.sh. Python 3.12 + uv, one container, deployed to the homelab K3s by Argo CD. **`plan.md` is the spec and roadmap** (phases, homelab change checklist, per-retailer known limitations); read it before starting work. Phase 1 (foundation) is done. Phase 2: the Micro Center adapter is done (fixture-tested, one live check passed); the eBay adapter (Browse API) is built and fixture-tested, waiting for its production keyset.

## Commands

```bash
make sync          # uv sync --frozen
make check         # lint + typecheck + test (what CI runs)
make test          # starts the Compose Postgres (127.0.0.1:55432) then pytest -m "not live"
make test-one T=tests/test_rules.py::test_repeat_interval
make migrate       # apply migrations to the dev DB
make image         # docker build
uv run bargain-goblin --config config.example.yaml validate-config
```

DB tests (`tests/test_engine_db.py`) skip if Postgres is unreachable. Run `make db-up` so they actually run. A new migration: change `db/schema.py`, then `DATABASE_URL=<dev db> uv run alembic revision --autogenerate -m "..."`, then review it. `uv run alembic check` must report no drift. Migrations live in `src/bargain_goblin/migrations` so they ship in the wheel/image.

Two CI workflows: `.github/workflows/ci.yml` (pushes the image K3s pulls, ghcr.io) and `.forgejo/workflows/ci.yml` (same checks on `forgejo-runner-1`, image to Forgejo's registry). Keep the check steps the same in both.

## Architecture (the parts that span files)

- `engine.py` is the pipeline shared by the one-shot CLI and `serve`. The order is: fetch (per-retailer sequential and throttled, retailers concurrent under a global semaphore, every adapter exception becomes a classified `ScrapeFailure`), then `identity.check_identity`, then `repo` persist, then `rules.evaluate`, then `rules.decide_notification`, then `repo.claim_notification`, then deliver.
- **Dedup is in the database.** A notification is inserted as `pending` with a unique `(listing_id, dedup_key)` before sending. The key embeds the last notification id, so overlapping runs collide instead of double-sending, and the next event after a send gets a fresh key. `listing_history` ignores failed scrapes, so a broken scraper can't fake "out of stock, then back in stock".
- **Overlap:** `db.session.run_lock` takes a Postgres advisory lock per job (`check`/`discover`/`prune`). A held lock gives exit code 4.
- `rules.py` is pure (no I/O, no clock reads); the clock is injected. Keep it that way: the rules and dedup tests depend on it.
- Adapters do all HTTP through `adapters/http.PoliteFetcher` (per-retailer min interval, retries, Retry-After, failure classification; a Cloudflare challenge is `access_denied` and is never retried or bypassed). Fixtures are cut from real pages with `scripts/make_fixture.py`. Micro Center only counts ship-to-home offers: the owner has no store nearby.
- Adapters (`adapters/base.py`) only return `Observation`s or raise `ScrapeError`. Every retailer is in `REGISTRY` with a `SupportLevel`; one without a factory is skipped and reported, never simulated.
- Exit codes (`engine.ExitCode`): 0 ok, 1 partial, 2 all failed or no runnable adapter, 3 config, 4 locked, 5 database. A run that found nothing, or had no listings to check yet, is 0 with a `note` in its summary: not something to alert on.
- `serve` runs croniter schedules in-process and serves `/metrics` (port 9108, named `metrics` in K8s so the cluster's Alloy scrapes it). It exists because there is no Pushgateway; don't switch to CronJobs without one.

## Rules that are easy to break

- Money is `Decimal` everywhere. `parse_money` rejects floats. YAML floats in config go through `repr()` first.
- Unknown is never favourable: a failed scrape is not "out of stock", unknown shipping is not "ships", and unknown marketplace/seller/identity fails any rule that needs it.
- Don't invent retailer endpoints or selectors; inspect the real site. Respect robots.txt and ToS. Never bypass Cloudflare challenges or CAPTCHAs; mark the adapter unsupported instead (Newegg and B&H currently block plain clients; see plan.md "Known limitations"). Provantage's robots.txt disallows `ClaudeBot`/`anthropic-ai`, so don't fetch it yourself.
- Default tests never hit live sites. Fixtures must be sanitized. Opt-in live tests are marked `live`.
- The ntfy URL is a secret (the topic is the password). Never log it or include it in errors.
- **Never store eBay seller usernames** (or any eBay user's personal data): the keyset is opted out of account-deletion notifications as "Not persisting eBay data". `Observation.seller` stays None for eBay; only feedback numbers are kept. eBay credentials never go in errors or logs.

## Homelab integration (sibling repos in `~/Code`; the user applies changes there)

- **K3s/Argo CD (`~/Code/k3s`):** Argo only has a deploy key for the k3s repo, so the Helm chart lives there: `kubernetes/workloads/bargain-goblin`, whose `values.yaml` holds the **production config (products, retailers)**. The Application (`kubernetes/apps/templates/bargain-goblin.yaml`) is gated by `bargainGoblin.enabled` and pins `bargainGoblin.imageTag` in `kubernetes/apps/values.yaml`. The GHCR image is **private** (the org doesn't allow public packages), so the pod pulls it with the `bargain-goblin-ghcr` Secret that `argocd.yml` writes from a vaulted classic PAT with only `read:packages`; K3s has no node-wide registry credentials. The local `gh` token lacks `read:packages`, so check the package with an authenticated registry request, not `gh api`. A config key added here must also be accepted by the deployed image, or the pod crash-loops (exit 3).
- **Postgres:** the CNPG `homelab-postgres` cluster (`homelab-postgres-rw.databases.svc:5432`), role and database `bargaingoblin`, TLS (`PGSSLMODE=require`). Role passwords are **Ansible-vaulted in the k3s repo** (`make secrets` → `postgres_<name>_password`) and written by `make argocd` as Secret `homelab-postgres-<name>` in the `databases` namespace only. `argocd.yml` has to copy it into the app namespace. The app accepts `DATABASE_URL` or `PGHOST`/`PGUSER`/`PGPASSWORD`/`PGDATABASE`.
- **Read access for Grafana:** `serve` grants the role in `BARGAIN_GOBLIN_READER_ROLE` (`grafanareader`, created by CNPG from k3s `homelabPostgres.readerRoles`) SELECT on all tables and on future ones (`db.migrate.grant_reader`). If the role doesn't exist yet it logs a warning; restart the pod once it does. Anything stored is visible to Grafana, so never store secrets (the ntfy URL) in a table.
- **Grafana (`~/Code/grafana`):** dashboards are JSON in `compose/config/grafana/dashboards/` (checked by `check-dashboards.py`); alert rules go in `rules.yaml` with tests in `scripts/alert-expr-tests.yaml`. App-health alerts use the existing homelab ntfy contact point; deal alerts use their own topic.
- Kestra isn't deployed; it can optionally call the one-shot CLI later. Never make it a dependency.
- Don't deploy or apply anything to the real cluster; the user does that.
