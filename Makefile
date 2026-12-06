PYTHON ?= python3

.PHONY: help install test lint run logs deploy build-binary clean

help:
	@echo "Chege Agent targets:"
	@echo "  make install       Install editable package with dev dependencies"
	@echo "  make test          Run full pytest suite + shell syntax checks"
	@echo "  make lint          Run ruff linter"
	@echo "  make run           Run Chege Agent locally (auto sandbox, open browser)"
	@echo "  make logs          Follow all local logs (app + llama.cpp + modelctl)"
	@echo "  make deploy        Deploy isolated Docker stack"
	@echo "  make build-binary  Build standalone binary via PyInstaller"
	@echo "  make clean         Remove build/dist/cache artifacts"

install:
	$(PYTHON) -m pip install -e ".[dev]"

test:
	$(PYTHON) -m pytest -v
	bash -n scripts/deploy.sh scripts/llamacpp.sh
	$(PYTHON) -m py_compile scripts/modelctl.py

lint:
	ruff check src tests

run:
	$(PYTHON) -m chege_agent.cli serve --open

logs:
	$(PYTHON) -m chege_agent.cli logs --all --follow

deploy:
	bash scripts/deploy.sh --isolated

build-binary:
	pyinstaller --clean --noconfirm packaging/chege-agent.spec

clean:
	rm -rf build dist .pytest_cache .ruff_cache .mypy_cache
