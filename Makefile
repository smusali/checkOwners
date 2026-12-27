# Contributor shortcuts around the documented uv commands.
# CI still runs those uv commands directly. Recipes expect a POSIX shell.

UV ?= uv
RUN := $(UV) run --frozen --all-extras --group dev

.DEFAULT_GOAL := help

.PHONY: help sync test lint format typecheck vulture check build docs hooks clean

help:
	@echo "make sync       Install locked dependencies, extras, and the dev group"
	@echo "make test       Run the full pytest suite"
	@echo "make lint       Run ruff check"
	@echo "make format     Format the tree with ruff"
	@echo "make typecheck  Run mypy"
	@echo "make vulture    Find unused code in src, tests, and tools"
	@echo "make check      Run pytest, ruff, mypy, and vulture"
	@echo "make build      Write the sdist and wheel to dist/"
	@echo "make docs       Build the documentation site"
	@echo "make hooks      Install the pre-commit hooks"
	@echo "make clean      Remove build, docs, and tool caches"

sync:
	$(UV) sync --frozen --all-extras --group dev

test:
	$(RUN) pytest

lint:
	$(RUN) ruff check .

format:
	$(RUN) ruff format .

typecheck:
	$(RUN) mypy

vulture:
	$(RUN) vulture

check:
	$(RUN) pytest
	$(RUN) ruff check .
	$(RUN) ruff format --check .
	$(RUN) mypy
	$(RUN) vulture

build:
	$(UV) build

docs:
	$(UV) run --frozen --group docs mkdocs build

hooks:
	$(RUN) pre-commit install

clean:
	rm -rf dist site .pytest_cache .mypy_cache .ruff_cache .hypothesis htmlcov
