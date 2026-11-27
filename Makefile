.DEFAULT_GOAL := help
SHELL := bash

IMAGE ?= ghcr.io/kcarterlabs/bargain-goblin
TAG ?= $(shell git rev-parse --short=12 HEAD 2>/dev/null || echo dev)
DEV_DB := postgresql+psycopg://bargain_goblin:dev-only-password@127.0.0.1:55432/bargain_goblin

.PHONY: help sync lint fmt typecheck test test-one test-live check db-up db-down migrate image run

help: ## List targets
	@grep -hE '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

sync: ## Install dependencies from uv.lock
	uv sync --frozen

lint: ## ruff check + format check
	uv run ruff check src tests
	uv run ruff format --check src tests

fmt: ## Auto-fix lint and format
	uv run ruff check --fix src tests
	uv run ruff format src tests

typecheck: ## mypy --strict on src
	uv run mypy src

test: db-up ## All offline tests (DB tests use the Compose Postgres)
	TEST_DATABASE_URL=$(DEV_DB) uv run pytest -m "not live"

test-one: ## One test: make test-one T=tests/test_rules.py::test_repeat_interval
	TEST_DATABASE_URL=$(DEV_DB) uv run pytest $(T)

test-live: ## Opt-in tests against real retailer sites
	uv run pytest -m live

check: lint typecheck test ## Everything CI runs

db-up: ## Start the dev Postgres (127.0.0.1:55432)
	docker compose up -d --wait postgres

db-down: ## Stop the dev Postgres (data volume kept)
	docker compose down

migrate: db-up ## Apply migrations to the dev DB
	DATABASE_URL=$(DEV_DB) uv run bargain-goblin migrate

image: ## Build the container image
	docker build -t $(IMAGE):$(TAG) -t $(IMAGE):latest .

run: ## Run the app container against the dev DB (needs .env and config.yaml)
	docker compose --profile app up --build app
