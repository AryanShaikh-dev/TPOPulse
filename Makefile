PYTHON ?= .venv/Scripts/python.exe

.PHONY: test lint typecheck check run

test:
	$(PYTHON) -m pytest -v

lint:
	$(PYTHON) -m ruff check .

typecheck:
	$(PYTHON) -m mypy app scripts tests

check: lint typecheck test

run:
	$(PYTHON) -m uvicorn app.main:app --host 127.0.0.1 --port 8000

