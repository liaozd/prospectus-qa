.PHONY: setup test lint mineru ingest-sample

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

# Ingest the sample documents (the task's sample set) into the knowledge base.
# Finished documents and finished MinerU parses are skipped, so this resumes.
SAMPLE_DOCS = f5872902,d336d607,54c7b3ab,d6867ff3,11463b65
ingest-sample:
	uv run python -m prospectus_qa ingest run --docs $(SAMPLE_DOCS)
