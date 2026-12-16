# The same paths as CI's lint job (.github/workflows/ci.yml): only the code this
# repository owns, never the third-party submodules under modules/.
LINT_PATHS = packages tests check_registry.py scripts
# The files mypy gates on in CI (the rest of packages/ has pre-existing errors).
MYPY_PATHS = packages/huri-events/huri_events \
	packages/huri-module-tts/huri_tts packages/huri-module-vad/huri_vad \
	packages/huri-module-stt/huri_stt packages/huri-module-tag/huri_tag \
	packages/huri-hub/huri_hub check_registry.py

# mypy reads huri-core's types from the installed package (it ships py.typed),
# but cannot see an editable install made by setuptools' import hook: with
# HURI_CORE_PATH=../huri-core (as for ./install.sh), it reads that checkout.
ifdef HURI_CORE_PATH
export MYPYPATH := $(HURI_CORE_PATH)
endif

CRITICAL_FILES = packages/huri-events/* \
	packages/huri-module-vad/* \
	packages/huri-module-stt/* \
	packages/huri-module-tag/* \
	packages/huri-module-tts/* \
	packages/huri-module-mov/* \
	packages/huri-module-emo/huri_emo/module.py \
	packages/huri-module-emo/huri_emo/aggregator.py \
	packages/huri-module-rag/huri_rag/rag.py \
	packages/huri-module-rag/huri_rag/question_aggregator.py \
	packages/huri-module-rag/huri_rag/qdrant_utils.py \
	packages/huri-module-rag/huri_rag/memory_maintenance.py
comma := ,
empty :=
space := $(empty) $(empty)
CRITICAL_PATH = $(subst $(space),$(comma),$(strip $(CRITICAL_FILES)))
CRITICAL_FLOOR = 75

# Run every check even if an earlier one fails, then fail at the end if any did.
lint:
	@rc=0; \
	for cmd in "black --check $(LINT_PATHS)" "isort --check-only $(LINT_PATHS)" \
		"flake8 $(LINT_PATHS)" \
		"mypy --check-untyped-defs --follow-imports=silent $(MYPY_PATHS)"; do \
		echo "==> $$cmd"; \
		$$cmd || rc=1; \
	done; \
	exit $$rc

# Rewrites the files lint checks.
format:
	black $(LINT_PATHS)
	isort $(LINT_PATHS)

test:
	pytest

# One spoken turn through the curated pipeline (models faked) and the curated
# events' wire round trip; `make test` leaves them out.
# tests/benchmarks spans packages; a package's own are in packages/<pkg>/tests/benchmarks.
BENCH_PATHS = tests/benchmarks $(wildcard packages/*/tests/benchmarks)
bench:
	pytest -o addopts= $(BENCH_PATHS) --benchmark-only --benchmark-columns=mean,median,rounds

# Benchmarks against another branch (BASE); SUMMARY is a file to append the tables
# to; RELEASE (a tag) is also compared, report only.
BASE ?= origin/dev
bench-compare:
	scripts/bench_compare.sh "$(BASE)" "$(SUMMARY)" "$(RELEASE)"

coverage-critical:
	coverage report --include='$(CRITICAL_PATH)' --skip-covered --fail-under=$(CRITICAL_FLOOR)

# Run lint and test even if lint fails, then fail at the end if either did.
check:
	@rc=0; \
	$(MAKE) --no-print-directory lint || rc=1; \
	$(MAKE) --no-print-directory test || rc=1; \
	exit $$rc

.PHONY: lint format test check coverage-critical bench bench-compare
