# Verification baseline for the DDA call-center app (plan task 1). Task 11 extends this with
# `verify` (full pytest, OpenAPI validation, Docker build smoke).
# Python commands run through the scaffold's uv wrapper; the scaffold's own gate is `bun run check`.
#
# Full suite, for reference: `bash tools/uv.sh run --no-sync --all-packages pytest -o asyncio_mode=auto \
# apps/api/tests apps/worker/tests packages/py -q`. As of task 1 it passes except three
# apps/api/tests/test_metrics.py cases whose `metric_reader` fixture ships with the optional
# `testing` capability, which this composition did not select (pre-existing, not a task-1 regression).

UV := bash tools/uv.sh run --no-sync
PYTHON_MODULE_ROOTS := apps/api/src apps/worker/src packages/py/cli/src packages/py/db/src packages/py/dda-call-center/src packages/py/env/src packages/py/utils/src

.PHONY: test lint typecheck check

test:
	$(UV) --all-packages pytest -o asyncio_mode=auto apps/api/tests/test_dda_health.py -q

lint:
	$(UV) ruff check .

typecheck:
	$(UV) mypy $(PYTHON_MODULE_ROOTS)

check: test lint typecheck
	bun run check
