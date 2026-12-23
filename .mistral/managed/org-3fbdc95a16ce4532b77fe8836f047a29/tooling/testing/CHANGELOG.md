# Changelog — `@mistralai-capabilities/testing`

Keep a Changelog format, lockstep versions. `### Breaking` lists what an app must do to upgrade.

## [Unreleased]

## [0.1.96] - 2026-12-11

### Changed

- The root `conftest.py`'s throwaway-database cleanup marks its `DROP DATABASE` as a reviewed
  false positive for SAST scanners (`# wiz-scan-ignore`, `# nosemgrep: avoid-sqlalchemy-text`):
  the name is one of the role's own databases matched to this file's throwaway pattern, quoted as an
  identifier. Wiz and semgrep stop reporting it in every app.

## [0.1.94] - 2026-12-08

### Added

- `tests/test_workspace_config.py::test_every_python_module_is_a_member` fails when an `apps/<x>`
  directory with a `pyproject.toml` is missing from `[tool.uv.workspace] members`, which no longer
  globs `apps/*`. Add the module there.

## [0.1.93] - 2026-12-07

### Changed

- The app's root `conftest.py` runs a workflow that a test awaits outside a worker in process, as
  `mistralai-workflows` 3 did: on SDK 4 it lifts the guard that refuses a workflow's entrypoint
  outside workflow code, and `execute_workflow` outside a workflow runs the child's entrypoint in
  place. Inside a test worker it still starts a real child. A test that wants SDK 4's behaviour runs
  the workflow on `mistralai.workflows.testing.create_test_worker`. The fixture calls the workflows
  capability's `run_workflows_inline`, and does nothing in an app without workflows.
- `tests/test_composed_env_contract.py` reads a package registry's committed descriptor from
  `.mistral/snapshots/<registry-id>/registry.json`, where the `mistral` CLI release that follows
  mistralai/dashboard#94378 commits it, and still from the legacy `.mistral/cache/*/registry.json`
  that current CLIs commit. A registry with more than one committed descriptor fails: keep the one
  the app was built against (usually the snapshot) and delete the rest.

### Fixed

- `conftest.py` caps `pytest-xdist` `-n auto` at `MAX_XDIST_WORKERS = 8` via
  `pytest_xdist_auto_num_workers` when `PYTEST_XDIST_AUTO_NUM_WORKERS` is unset, avoiding worker
  starvation on high-core CI nodes running CPU-limited pods.
- `tests/test_workspace_config.py` catches `(OSError, UnicodeDecodeError, tomllib.TOMLDecodeError)`
  instead of bare `Exception`, so apps enabling Ruff `BLE001` pass without patching the vendored
  test.

## [0.1.89] - 2026-12-02

### Changed

- `bash tools/testing.sh test` and `test-cov` run pytest-xdist with `--dist worksteal`: a worker
  that runs out of tests takes queued ones from a busy worker, so one slow test file no longer
  holds up the end of the run.

## [0.1.88] - 2026-12-01

### Changed

- `tests/test_lock_provenance.py` passes on a `uv.lock` locked through a package mirror the app
  declares as its default index. It fails when an index a `pyproject.toml` declares, other than the
  default one, is not `explicit = true`, and it lists any file locked from an undeclared mirror that
  doesn't keep PyPI's file paths, since CI and the image build can't install those.

## [0.1.84] - 2026-11-26

### Fixed

- The live-Postgres contract suites (`*_pg.py`) no longer run in the app's own database, and drop
  its tables there, when `DATABASE_URL` or `RUN_PG_CONTRACT` is set only in the root `.env` rather
  than exported. The root `conftest.py` now loads `.env` first (the shell still wins), so
  `RUN_PG_CONTRACT=1 bash tools/uv.sh run pytest` gets a throwaway database however the two
  variables are set. An existing app takes the new `conftest.py`.
- A live-Postgres contract run (`RUN_PG_CONTRACT`) starts by dropping the throwaway databases a
  crashed test process left behind (an OOM-killed or segfaulted pytest-xdist worker never ran its
  cleanup): every `<database>_<run>_<process>` of the `DATABASE_URL` database that no live process
  holds, printed as `RUN_PG_CONTRACT: dropped ...`. Each test process now keeps one extra idle
  session, named after its database, open on the `DATABASE_URL` database for its whole run, so a
  run going on against the same server keeps its database even between two tests. That session turns
  off Postgres's `idle_session_timeout` for itself; a proxy or pooler that drops idle connections
  still ends it early. A custom `--testrunuid` or xdist worker id is hashed into the database name,
  so those databases are pruned too. A run started by an older `conftest.py` holds no such session:
  between two tests, its database can be dropped by a newer run on the same server. An existing app
  takes the new file.
- `metric_reader` returns an observable instrument's point once, at its latest level: `points()`
  appended every collection, so reading `db.client.connection.count` twice returned `[3, 3]`, and
  `total()` added up every read's level (level 2, read, level 1 gave 3). A delta point (a counter,
  up-down counter or histogram) is still kept from every collection; the other points are now the
  latest collection's, so a series its callback stopped reporting is gone, as it is from the SDK's
  export. An existing app takes the new `conftest.py`.
- The coverage floors in `tools/testing.sh` no longer pass coverage just below them. `test-web-cov`
  passed 55.995% against the 56% floor because it compared the rounded "56.00%", and `test-cov`
  passed from 80.5% against 81% because pytest-cov's `--cov-fail-under` rounds the total to
  `.coveragerc`'s precision first. Both suites now go through `tools/coverage-gate.sh`, which compares
  the covered and total counts exactly: `test-cov` writes `coverage.xml` and gates it at
  `PY_COVERAGE_MIN` (81) on lines and branches together, and a missed Python floor now prints
  `coverage-gate: FAILED` instead of pytest-cov's `Required test coverage of 81% not reached`.
  `.coveragerc` reports two decimals (`precision = 2`). A floor takes at most two decimals. An app that
  sat between 80.5% and 81% fails `test-cov` until it adds tests.

## [0.1.83] - 2026-11-19

### Fixed

- `tests/test_lock_provenance.py` passes a `uv.lock` taken through a company package firewall that
  mirrors PyPI: a package locked from an index the workspace does not declare counts as the default
  index's when every file sits under PyPI's own `/packages/` storage path. A package from any other
  undeclared index, from the private index with nothing binding it, or bound and locked from
  anywhere else, still fails. An existing app takes the new file.

## [0.1.76] - 2026-11-10

### Added

- `metric_reader` fixture: an in-memory meter provider for the run. `total(name, attributes)` sums
  what the test recorded on the matching points (a counter's values, a histogram's recordings), and
  `points(name, attributes, **matching)` returns them. `attributes` is a mapping, so dotted keys
  read `{"http.route": "/api/x"}`.

## [0.1.67] - 2026-11-02

### Added

- `PYTEST_WORKERS` sets the pytest-xdist worker count of `tools/testing.sh test` and `test-cov`
  (and so of `bun run check`), default `auto` (one per CPU): `PYTEST_WORKERS=1 bun run check` keeps a
  shared or loaded host responsive. The runners pass `-n` on the command line, so `PYTEST_ADDOPTS`
  and pytest.ini could not lower it.

## [0.1.63] - 2026-10-29

### Fixed

- The live-Postgres contract suites no longer drop the tables of the `DATABASE_URL` database when
  run without pytest-xdist (`bunx nx run db:test-pg-contract`, or `pytest` without `-n`): like an
  xdist worker, that single process now runs them in a throwaway database of its own
  (`<database>_<run>_main`, dropped when it ends), so pointing `DATABASE_URL` at a running stack no
  longer wipes it. That run now also needs a `DATABASE_URL` role with `CREATEDB`, as `-n` already
  did; a role without it stops the run with one clear error.

## [0.1.61] - 2026-10-28

### Fixed

- The live-Postgres contract suites no longer race each other under pytest-xdist: each worker now
  runs them in a database of its own (`<database>_<run>_<worker>`, created when the worker starts and
  dropped when it ends) instead of relying on `--dist loadgroup`, which pytest 9.2 silently broke
  (pytest-xdist 3.8 no longer groups the tests). The runners drop `--dist loadgroup`. Under `-n`,
  the `DATABASE_URL` role needs `CREATEDB`; a run killed before its cleanup leaves its
  `<database>_<run>_gw<n>` databases behind.

## [0.1.34] - 2026-10-19

### Changed

- The root `conftest.py` sets `MISTRAL_SECRETS_ENABLED=false`: tests never read the Mistral
  workspace secrets, even with `MISTRAL_API_KEY` in the `.env`.
