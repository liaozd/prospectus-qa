.PHONY: setup test lint mineru ingest-sample reproduce compare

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

# --- Reproduce the reported numbers ------------------------------------------
# `make reproduce` answers the gold questions with one model profile and scores
# the answers. One directory, results/<profile>/<variant>/, then holds the four
# files of a run: questions.jsonl, answers.jsonl, answers.run.json (the
# profile, models, configuration digests and code version behind the answers)
# and report.json (the metrics, with that record attached).
#
#   PROFILE   model profile; default: the active one in config/models.yaml
#   VARIANT   default | no_verifier | single_agent
#   ROUTING   auto | doc_only (a doc_only run gets its own directory)
#   SUBSET    gold subsets to answer, e.g. official; default: every subset
#
# `make compare` runs every variant in turn and prints them side by side:
# results/<profile>/compare.json and compare.md. Both targets always run, and
# a hosted profile bills every question again.
VARIANTS := default no_verifier single_agent
VARIANT_FLAGS_default :=
VARIANT_FLAGS_no_verifier := --variant verifier=off
VARIANT_FLAGS_single_agent := --variant single_agent=on

VARIANT ?= default
ROUTING ?= auto
SUBSET ?= official,supplementary
GOLD_DIR ?= questions/gold
TRACES_ROOT ?= artifacts/traces

ifeq ($(filter $(VARIANT),$(VARIANTS)),)
$(error unknown VARIANT '$(VARIANT)'; choose one of: $(VARIANTS))
endif

# doc_only runs are kept apart from the default routing's results.
ROUTING_TAG := $(if $(filter-out auto,$(ROUTING)),_$(ROUTING),)
RUN_DIR = results/$(PROFILE)/$(VARIANT)$(ROUTING_TAG)
TRACES_DIR = $(TRACES_ROOT)/$(PROFILE)/$(VARIANT)$(ROUTING_TAG)

# The profile of a run is resolved once per make, and only for the targets
# that need it, because the lookup starts an interpreter.
ifeq ($(filter reproduce compare,$(MAKECMDGOALS)),)
PROFILE =
else
PROFILE := $(shell uv run python -m prospectus_qa profile 2>/dev/null)
ifeq ($(PROFILE),)
$(error cannot resolve the model profile: run `uv run python -m prospectus_qa profile` to see why, or pass PROFILE=name)
endif
endif
export PROFILE

reproduce:
	uv run python -m prospectus_qa questions --gold-dir $(GOLD_DIR) --subset $(SUBSET) -o $(RUN_DIR)/questions.jsonl
	uv run python run.py --input $(RUN_DIR)/questions.jsonl --output $(RUN_DIR)/answers.jsonl \
		--profile $(PROFILE) --routing $(ROUTING) --traces $(TRACES_DIR) $(VARIANT_FLAGS_$(VARIANT))
	uv run python -m prospectus_qa evaluate --answers $(RUN_DIR)/answers.jsonl \
		--gold-dir $(GOLD_DIR) --subset $(SUBSET) -o $(RUN_DIR)/report.json

compare:
	@for variant in $(VARIANTS); do \
		$(MAKE) --no-print-directory reproduce VARIANT=$$variant || exit 1; \
	done
	uv run python -m prospectus_qa compare --gold-dir $(GOLD_DIR) --subset $(SUBSET) \
		$(foreach variant,$(VARIANTS),--variant $(variant)=results/$(PROFILE)/$(variant)$(ROUTING_TAG)/answers.jsonl) \
		-o results/$(PROFILE)/compare$(ROUTING_TAG).json
