# `make check` is the one gate every agent and the integrator run.
RUN := uv run --frozen --no-sync
PY_DIRS := contracts fakes src tests $(wildcard eval) $(wildcard scripts/*.py)

.PHONY: check setup lint types validate test format clean

check: setup lint types validate test
	@echo "make check: OK"

setup:
	@uv sync --frozen --quiet

lint:
	$(RUN) ruff check $(PY_DIRS)
	$(RUN) ruff format --check $(PY_DIRS)

types:
	$(RUN) mypy $(PY_DIRS)

# Import rules, packs, fixtures and labels. Folders that are absent or empty are fine.
validate:
	$(RUN) python -m contracts.validate

# The network block lives in tests/conftest.py, so plain `pytest` is blocked too.
test:
	$(RUN) pytest

format:
	$(RUN) ruff check --fix $(PY_DIRS)
	$(RUN) ruff format $(PY_DIRS)

clean:
	rm -rf .venv .mypy_cache .ruff_cache .pytest_cache
