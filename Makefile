.PHONY: setup test lint mineru

# Install the dependencies pinned in uv.lock into .venv.
setup:
	uv sync

# Run the test suite.
test:
	uv run pytest

# Static checks.
lint:
	uv run ruff check src tests scripts run.py

# Install the pinned MinerU environment into tools/mineru/.venv. Ingestion
# calls its mineru-kit; it is separate because mineru and pydantic-ai need
# conflicting versions of the openai package.
mineru:
	uv sync --project tools/mineru
