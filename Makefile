# Verification baseline for the DDA call-center app (plan task 1). Task 11 adds `verify` (full
# unfiltered pytest, Ruff, mypy, whole-app OpenAPI validation, scaffold checks) and `eval` (the
# synthetic call-flow evaluation). Approved scope amendment (plan task 11, commit 380d3d7): the
# Docker build smoke is NOT RUN in this unprivileged sandbox — dockerd cannot start as uid 999
# and no rootless tooling is available. Every other check runs unfiltered: no coverage-floor
# change, no test exclusions, no skipped failures.
#
# Full suite, for reference: `bash tools/uv.sh run --no-sync --all-packages pytest -o asyncio_mode=auto \
# apps/api/tests apps/worker/tests packages/py -q`. As of task 1 it passes except three
# apps/api/tests/test_metrics.py cases whose `metric_reader` fixture ships with the optional
# `testing` capability, which this composition did not select (pre-existing, not a task-1 regression).

UV := bash tools/uv.sh run --no-sync
PYTHON_MODULE_ROOTS := apps/api/src apps/worker/src packages/py/cli/src packages/py/db/src packages/py/dda-call-center/src packages/py/env/src packages/py/utils/src

# The live-Postgres suites (the DDA route and call-flow tests, and the RUN_PG_CONTRACT contract
# suites) create and drop throwaway databases, so they need a loopback-only Postgres URL. Export
# DDA_TEST_DATABASE_URL before running `make verify` or `make eval`, for example:
#   export DDA_TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/postgres
# No URL or credential is committed here; the guard below fails closed when it is unset.
DDA_TEST_DATABASE_URL ?=

# The deterministic offline test environment (mirrors the workspace pytest bootstrap): payload
# encryption, SDK telemetry, and the workspace secrets source stay off so no check can make a
# live call.
VERIFY_ENV := TEMPORAL_PAYLOAD_ENCRYPTION=null MISTRAL_SECRETS_ENABLED=false MISTRAL_SDK_TELEMETRY=false

.PHONY: test lint typecheck check verify eval

test:
	$(UV) --all-packages pytest -o asyncio_mode=auto apps/api/tests/test_dda_health.py -q

lint:
	$(UV) ruff check .

typecheck:
	$(UV) mypy $(PYTHON_MODULE_ROOTS)

check: test lint typecheck
	bun run check

# Full unfiltered verification (plan task 11): the whole pytest suite including the live-Postgres
# and workflow-testing suites, Ruff, mypy, whole-app OpenAPI validation, and the scaffold checks
# (which include the Testing capability's coverage gate). The Docker build smoke is NOT RUN (see
# the header); it remains required before any real deployment.
verify:
	@test -n "$(DDA_TEST_DATABASE_URL)" || { echo "set DDA_TEST_DATABASE_URL to a loopback-only Postgres URL (the live-DB suites create and drop throwaway databases)"; exit 1; }
	$(VERIFY_ENV) DDA_TEST_DATABASE_URL="$(DDA_TEST_DATABASE_URL)" RUN_PG_CONTRACT=1 \
		$(UV) --all-packages pytest -o asyncio_mode=auto -q
	$(UV) ruff check .
	$(UV) mypy $(PYTHON_MODULE_ROOTS)
	$(UV) gen-openapi --check
	bun run check

# The synthetic call-flow evaluation baseline (plan task 11): 20 synthetic cases through the real
# app/worker composition with injectable mocks; passes at average >= 0.8 with zero go-live
# blockers. Run before the pilot and before every prompt or model change.
eval:
	@test -n "$(DDA_TEST_DATABASE_URL)" || { echo "set DDA_TEST_DATABASE_URL to a loopback-only Postgres URL (the live-DB suites create and drop throwaway databases)"; exit 1; }
	$(VERIFY_ENV) DDA_TEST_DATABASE_URL="$(DDA_TEST_DATABASE_URL)" \
		$(UV) --all-packages python -m evals.models evals/call_center_cases.jsonl
