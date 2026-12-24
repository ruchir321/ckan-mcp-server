.PHONY: help sync sync-hybrid lint format-check test check docker-build

help:
	@echo "sync          Install locked zero-ML development dependencies"
	@echo "sync-hybrid   Install locked development + optional local hybrid/rerank dependencies"
	@echo "lint          Run Ruff lint checks"
	@echo "format-check  Verify Ruff formatting"
	@echo "test          Run the offline test suite"
	@echo "check         Run lint, formatting, and tests"
	@echo "docker-build  Build the production image"

sync:
	uv sync --extra dev --frozen

sync-hybrid:
	uv sync --extra dev --extra hybrid --frozen

lint:
	uv run ruff check .

format-check:
	uv run ruff format --check .

test:
	uv run pytest -q

check: lint format-check test

docker-build:
	docker build -t ckan-mcp-server .
