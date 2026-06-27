# microstructure-research — developer Makefile
#
# Run `make help` to see available targets.

.DEFAULT_GOAL := help
.PHONY: help install test lint format serve clean

PYTHON ?= python3
PIP    ?= pip
PORT   ?= 8000
HOST   ?= 0.0.0.0

help: ## Show this help message
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n  make \033[36m<target>\033[0m\n\nTargets:\n"} \
	     /^[a-zA-Z_-]+:.*?##/ { printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

install: ## Install package + dev extras in editable mode
	$(PIP) install -e ".[dev]"

test: ## Run the pytest test suite
	pytest

lint: ## Run ruff linter (no fixes)
	ruff check .

format: ## Auto-format with ruff + black
	ruff format .
	black .

serve: ## Run the FastAPI app locally with uvicorn --reload
	uvicorn project003.app:app --host $(HOST) --port $(PORT) --reload

clean: ## Remove caches and compiled artifacts
	find . -type d -name "__pycache__" -prune -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	rm -rf .pytest_cache .ruff_cache .mypy_cache build dist *.egg-info
