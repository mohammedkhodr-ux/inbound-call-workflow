# DDA inbound call workflow

A Mistral Apps workspace for the Digital Dubai Authority (DDA) call-center pilot: a bilingual
(Arabic/English) inbound call flow where a citizen calls DDA through Genesys Cloud, authenticates
with UAEPASS, speaks to a Mistral Voice Agent grounded in ServiceNow tickets, and receives an
email and SMS with the call summary and a feedback survey link after the call.

- **Design spec:** `docs/brainstorming/specs/2026-12-22-dda-call-center-design.md`
- **Implementation plan:** `docs/superpowers/plans/2026-12-22-dda-call-center.md`
- **Deployment runbook (external pilot prerequisites):** `docs/deployment.md`
- **Genesys side contract:** `genesys/architect-flow.md`
- **Evaluation rubrics:** `evals/rubrics.md`

## Layout

- `apps/api` — FastAPI backend: Genesys and Mistral webhook intake, UAEPASS OIDC callback, the
  allowlisted Call API (`/call-api/*`, no close-ticket operation), and the feedback survey.
- `apps/worker` — the durable wrap-up workflow and the internal crash reconciler (no public
  listener).
- `packages/py/dda-call-center` — shared domain code: models, repositories, security primitives,
  services (authentication, context, tickets, consent, wrap-up, outbox, reconciler,
  notifications), adapter protocols, and in-memory mocks.
- `packages/py/db` — SQLModel tables and Alembic migrations.
- `evals` — the synthetic end-to-end evaluation harness (`models.py`), the 20-case synthetic
  case set (`call_center_cases.jsonl`), and the judge rubrics (`rubrics.md`).

## Verification

All external systems are replaced by injectable in-memory mocks; tests and evaluations make no
real network calls and use synthetic data only. The live-DB suites create and drop throwaway
databases on a loopback-only Postgres, so export its URL first:

```bash
export DDA_TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/postgres
```

- `make verify` — the full unfiltered gate: the whole pytest suite (including the live-Postgres
  and workflow-testing suites), Ruff, mypy, whole-app OpenAPI validation (`gen-openapi --check`),
  and the scaffold checks (`bun run check`, which includes the Testing capability's 81% coverage
  gate). **Docker build smoke: NOT RUN** in this unprivileged sandbox (approved scope amendment,
  plan task 11) — it remains required before any real deployment.
- `make eval` — the synthetic call-flow evaluation baseline: 20 cases through the real app/worker
  composition; passes at average >= 0.8 with zero go-live blockers (any identity breach or
  unauthorized ticket closure blocks go-live regardless of the average). Run before the pilot and
  before every prompt or model change.
- `make test` / `make lint` / `make typecheck` / `make check` — the task-1 baseline targets.
- `bun run install-all` — install both workspaces with the package.json-pinned Bun toolchain.

## Scope limits

Production telephony stays disabled until Mistral confirms the Genesys call-correlation
mechanism; production cutover requires a separate explicit approval. See `docs/deployment.md` for
every external pilot prerequisite — real provider transports, provider read-back, and the full
deployment composition remain external prerequisites until supplied.
