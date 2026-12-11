.PHONY: install test check run

install:
	pip install -e ".[dev]"

test:
	python -m pytest -q

check:
	python -m compileall -q src tests
	python -m pytest -q

run:
	uvicorn finance_platform.api.app:app --reload
