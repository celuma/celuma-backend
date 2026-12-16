.PHONY: help setup install install-dev lint test-unit build clean

help: ## Show this help message
	@echo "Celuma API - Available Commands:"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

setup: ## Setup virtual environment
	python3 -m venv .venv
	@echo "Virtual environment created. Activate it with: source .venv/bin/activate"

install: ## Install runtime dependencies only (what the production image ships)
	python3 -m pip install -r requirements.txt

install-dev: ## Install runtime + test dependencies (use this to run the suite)
	python3 -m pip install -r requirements-dev.txt

lint: ## Run critical Python static checks
	python3 -m ruff check app tests alembic

test-unit: ## Run the isolated unit test allowlist with coverage
	python3 -I scripts/run_unit_tests.py

build: ## Build Docker image
	docker build -t celuma-backend .

clean: ## Clean up Docker images and containers
	docker system prune -f
	docker image rm celuma-backend 2>/dev/null || true
