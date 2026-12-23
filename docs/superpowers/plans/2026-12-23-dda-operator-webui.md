# DDA Operator Web UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
>
> **Execution note:** `superpowers:subagent-driven-development` is not installed in this session. Fresh generic builder and reviewer subagents are used with the same task and independent-review gates.

**Goal:** Build a bilingual synthetic post-call operator console with audited contact reveals and idempotent ServiceNow notes and escalation.

**Architecture:** A capability-provided TanStack Start frontend calls same-origin FastAPI operator routes through the Mistral gateway. Postgres stores call review data, hashed operator sessions, and append-only audit events; the existing injectable ServiceNow gateway supplies ticket projections and mocked writes.

**Tech Stack:** React 19.3.1, TanStack Start 1.170.1, TanStack Router 1.171.0, TanStack Query 5.108.7, Tailwind CSS 4.3.5, TypeScript ^6, FastAPI >=0.143, SQLModel, Alembic, PostgreSQL, Bun 1.4.4, pytest, bun test.

**Spec:** `docs/brainstorming/specs/2026-12-23-dda-operator-webui-design.md`

## Global Constraints

- Use `mistralai-capabilities/frontend/tanstack-start` 0.1.102 and its auto-activated FastAPI integration; do not hand-build the scaffold or edit `src/routeTree.gen.ts`.
- Use `bun run install-all` and `bash tools/uv.sh`; keep Bun pinned at 1.4.4. Do not use bare `bun install` or `uv sync`.
- Synthetic data and injectable mocks only. Every process started for local verification, including Postgres and the Mistral gateway, uses loopback-only listeners. Capability-generated deployment defaults are not executed in this sandbox. No public listener, tunnel, real credentials, real citizen data, deployment, or production cutover.
- `operator_demo_enabled` defaults to `False`; the only sign-in identity is `synthetic-operator` with role `operator`, and only when explicitly enabled for the demo.
- Raw session and CSRF tokens are never persisted or logged and are exposed to the browser only in their cookies. Postgres stores SHA-256 hashes. Every secured route checks session expiry, revocation, and role; mutations check CSRF.
- Initial queue and detail payloads contain no full contact details, identity subject, OIDC/PKCE material, context tokens, call-session IDs, webhook secrets, or provider credentials.
- Contact reveal is a separate audited action. Audit records never contain revealed contact values, raw tokens, or provider response bodies.
- Work notes and escalation require non-empty reasons and stable idempotency keys. Pending action and audit records commit before the provider write. Retries re-read and never blindly repeat uncertain writes.
- No operator close-ticket route or method. Sentiment is informational only. The existing voice-agent `/call-api/*` surface remains unchanged.
- English and Arabic copy is complete, Arabic uses `dir="rtl"`, and all operator content renders as untrusted text with keyboard-accessible controls.
- Preserve the existing 651 tests, 20 evaluation cases, Ruff, mypy, OpenAPI, scaffold checks, and 81% coverage floor. Add checks; never exclude tests or lower the floor.
- The prototype-specific Docker amendment applies: run every static and integration check, report the new web Docker build as NOT RUN, and keep it mandatory before any real deployment.

## Review Focus

1. Copied, expired, revoked, or wrong-role sessions and missing CSRF tokens must fail closed without data or side effects. Pin with `test_revoked_and_expired_sessions_fail_closed` and `test_mutations_require_csrf` in Task 3.
2. Initial API payloads must not leak contact details or voice credentials. Pin with `test_initial_call_payloads_exclude_contact_and_voice_secrets` in Task 4 and frontend payload tests in Tasks 6–8.
3. A crash after a provider write but before completion must not duplicate notes or escalation on retry. Pin with `test_retry_after_provider_success_does_not_duplicate_write` in Task 5.
4. Arabic layout and untrusted ticket or summary text must remain safe and readable. Pin with `test_arabic_layout_and_untrusted_text_are_safe` in Tasks 8 and 9.
5. Provider failures and conflicting ticket state must produce review, not blind retries. Pin with `test_provider_failure_preserves_review_without_blind_retry` in Tasks 5 and 10.

## Task 1: Add the supported frontend scaffold

**Files:**
- Modify: `.mistral/capabilities.json`, `package.json`, `bun.lock`, `bunfig.toml`, `mistral.json`, `uv.lock` if the CLI changes it.
- Create through the capability CLI: `apps/web/`, `packages/ts/fastapi-tanstack-start/`, `tools/gen-types.sh`, `deploy/docker/Dockerfile.web`, `.agents/skills/tanstack-start/SKILL.md`, `oxlint-configs/tanstack-start.ts`, `.mistral/root-contributions.json`.
- Generate: `apps/api/openapi.json`, `apps/web/src/api/generated/`.

**Interfaces:**
- Consumes: existing FastAPI OpenAPI routes.
- Produces: `web:gen-routes`, `web:build`, `web:test`, `web:check`, and `fastapi-tanstack-start:gen-types[-check]` targets plus the typed API client used in Tasks 6–9.

- [x] Run `bunx nx run web:check` before installation; expect FAIL because the web project does not exist.
- [x] Run `mistral apps capability add mistralai-capabilities/frontend/tanstack-start 0.1.102 --yes`; inspect the reconciliation and keep only capability-generated changes.
- [x] Run `bun run install-all` and confirm pinned Bun 1.4.4, then `bunx nx run web:gen-routes` and `bunx nx run fastapi-tanstack-start:gen-types`.
- [x] Run `bunx nx run web:test`, `bunx nx run web:check`, `bunx nx run fastapi-tanstack-start:gen-types-check`, and `bun run check`; expect PASS.
- [x] Read `.agents/skills/tanstack-start/SKILL.md` before editing generated source in later tasks.
- [x] Stage exact generated paths and commit `feat: add operator web frontend scaffold`.

## Task 2: Add operator session and audit persistence

**Files:**
- Create: `packages/py/db/src/db/models/operator_session.py`, `packages/py/db/src/db/models/operator_audit_event.py`.
- Create: `packages/py/db/src/db/migrations/versions/c7a1f4a2b9d3_add_operator_session_and_audit.py` with `down_revision = "bc50f7b31473"`.
- Create: `packages/py/dda-call-center/src/dda_call_center/operator/__init__.py`, `models.py`, `repository.py`.
- Test: `packages/py/dda-call-center/tests/test_operator_repository.py`.

**Interfaces:**
- Produces: `OperatorSessionRecord` and `OperatorAuditEvent` DTOs.
- Produces: `OperatorRepository.create_session(record)`, `get_session_by_token_hash(token_hash)`, `revoke_session(session_id, revoked_at)`, `append_audit(event)`, `list_audit_events(call_id)`.

- [x] Write repository tests for unique token hashes, expiry fields, revocation, audit append/read, and absence of audit update/delete methods; run them and expect FAIL because the modules do not exist.
- [x] Implement the two SQLModel tables and migration exactly as the spec defines, including unique `session_token_hash` and nullable-unique action `idempotency_key`.
- [x] Implement `OperatorRepository` with async sessions and value-free errors; do not add audit mutation methods.
- [x] Run `bash tools/uv.sh run --no-sync --all-packages pytest -o asyncio_mode=auto packages/py/dda-call-center/tests/test_operator_repository.py -q` with loopback Postgres; expect PASS.
- [x] Run migration upgrade, `alembic check`, downgrade to `bc50f7b31473`, re-upgrade, and the migration test modules; expect PASS and no drift.
- [x] Commit `feat: add operator session and audit persistence`.

## Task 3: Add operator sessions, CSRF, and sign-in routes

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/operator/session.py`.
- Create: `apps/api/src/api/operator/__init__.py`, `dependencies.py`, `schemas.py`.
- Create: `apps/api/src/api/routers/api/operator/__init__.py` with `segment = "operator"` and explicit empty dependencies, `session.py`, and `secured/__init__.py` with `segment = ""` and `dependencies = (Depends(require_operator),)`.
- Modify: `packages/py/env/src/env/dda_call_center.py`, `.env.example`.
- Test: `packages/py/dda-call-center/tests/test_operator_session.py`, `apps/api/tests/test_operator_session_routes.py` (renamed to avoid pytest same-basename collection collisions).

**Interfaces:**
- Consumes: Task 2 `OperatorRepository` and `OperatorSessionRecord`.
- Produces: `OperatorPrincipal(session_id, operator_id, role, expires_at)` and `IssuedOperatorSession(principal, session_token, csrf_token)` with raw fields `repr=False`.
- Produces: `OperatorSessionService.issue(operator_id: str) -> IssuedOperatorSession`, `authenticate(session_token: str) -> OperatorPrincipal`, `revoke(session_token: str) -> None`, and `validate_csrf(principal: OperatorPrincipal, csrf_token: str) -> bool`.
- Produces: `require_operator` and `require_operator_csrf` dependencies and `OperatorSessionResponse(operator_id, role, expires_at)`.

- [x] Add `operator_demo_enabled: bool = False` and `operator_session_ttl_seconds: int = 3600` with a 60–28800 range; declare both empty in `.env.example`.
- [x] Write `test_revoked_and_expired_sessions_fail_closed`, raw-token hash checks, wrong-role checks, `test_mutations_require_csrf`, and `test_sign_in_rejects_cross_origin`; expect FAIL before implementation.
- [x] Implement random 32-byte session and CSRF tokens, SHA-256 lookups, constant-time CSRF comparison, expiry/revocation checks, and the single allowlisted demo identity.
- [x] Implement `POST /api/operator/session` and `DELETE /api/operator/session`. Require a same-origin `Origin` on sign-in and the CSRF token on authenticated mutations. Set `dda_operator_session` HTTP-only and `dda_operator_csrf` readable cookies, both `SameSite=Lax`, `Path=/`, the configured max age, and `Secure` only on HTTPS. Sign-out revokes the server record and clears both cookies.
- [x] Give every new route a summary and description. Run both test files with loopback Postgres, then Ruff and mypy; expect PASS.
- [x] Commit `feat: add operator session security`.

## Task 4: Add call queue, detail, and contact-reveal APIs

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/operator/read_models.py`.
- Modify: `operator/repository.py`.
- Create: `apps/api/src/api/routers/api/operator/secured/calls.py`.
- Create: `apps/api/tests/support/operator.py`, `apps/api/tests/test_operator_calls.py`, `packages/py/dda-call-center/tests/test_operator_read_models.py`.

**Interfaces:**
- Consumes: Task 2 repository/audit DTOs, Task 3 `OperatorPrincipal`, existing `CallRepository`, and `ServiceNowGateway`.
- Produces: `CallQueueFilter(review_state: Literal["all", "open", "required"] = "all", language: str | None = None, disposition: str | None = None, limit: int = 50)` with limit 1–50, `CallQueueItem`, `TicketProjection`, `DeliveryEvent`, `CallDetail`, and `ContactDetails(full_name: str | None, email: str | None, phone_number: str | None)`.
- Produces: `OperatorReadService.list_calls(filter: CallQueueFilter) -> list[CallQueueItem]`, `get_call(call_id: UUID) -> CallDetail`, and `reveal_contact(call_id: UUID, principal: OperatorPrincipal) -> ContactDetails` with at most 50 queue rows and five concurrent ticket projections. `get_call` raises value-free `OperatorCallNotFound`, mapped to 404.

- [x] Write `test_initial_call_payloads_exclude_contact_and_voice_secrets`, queue filter/review mapping tests, bounded-concurrency tests, and contact-reveal audit tests; expect FAIL before implementation.
- [x] Implement queue reads only for calls with a `WrapupOutbox` row. Compute `review_state="required"` for incomplete wrap-up, non-completed ticket intents, failed/pending delivery, or ticket projection failure; otherwise use `"open"`.
- [x] Read ticket ID, subject, state, sentiment, and work notes through `ServiceNowGateway`; use `ticket_count=None` when projection fails. Read summary, consent, notifications, and survey data from Postgres.
- [x] Implement `GET /api/operator/calls`, `GET /api/operator/calls/{call_id}`, and CSRF-protected `POST /api/operator/calls/{call_id}/contact-reveal`. Contact reveal appends `contact_reveal` audit before returning full synthetic identity fields.
- [x] Regenerate OpenAPI and the typed client with `bunx nx run fastapi-tanstack-start:gen-types`; commit both generated outputs.
- [x] Run both test files, `gen-openapi --check`, Ruff, and mypy; expect PASS.
- [x] Commit `feat: add operator call review API`.
- [x] Review follow-up: keep Task 4 DTOs in `read_models.py` with `operator/models.py` unchanged; filter review state before the final limit using bounded newest-first batches while preserving the queue limit and five-projection concurrency bound.

## Task 5: Add audited, idempotent operator ticket actions

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/operator/actions.py`.
- Modify: `operator/models.py`, `operator/repository.py`.
- Modify (review follow-up): `packages/py/db/src/db/models/dda_call_center.py` (`ticket_actions.idempotency_key` widened to VARCHAR(275)) and `packages/py/db/src/db/models/operator_audit_event.py` (`operator_audit_events.idempotency_key` widened to VARCHAR(275)).
- Create (review follow-up): `packages/py/db/src/db/migrations/versions/e8b3f1a9c2d4_widen_operator_idempotency_keys.py` with `down_revision = "c7a1f4a2b9d3"`.
- Create: `apps/api/src/api/routers/api/operator/secured/tickets.py`.
- Test: `packages/py/dda-call-center/tests/test_operator_actions.py`, `apps/api/tests/test_operator_tickets.py`.

**Interfaces:**
- Consumes: Task 3 `OperatorPrincipal`, Task 4 `TicketProjection`, existing `Ticket`, `TicketUpdate`, `TicketIntent`, and `ServiceNowGateway`.
- Produces: `OperatorActionResult(idempotency_key: str, action: Literal["work_note", "escalation"], status: Literal["completed", "failed", "review"], ticket: Ticket | None)`.
- Produces: `OperatorTicketService.add_work_note(principal: OperatorPrincipal, call_id: UUID, ticket_id: str, note: str, reason: str, idempotency_key: str) -> OperatorActionResult` and `escalate_ticket(principal: OperatorPrincipal, call_id: UUID, ticket_id: str, reason: str, idempotency_key: str) -> OperatorActionResult`.
- Produces: repository `get_action`, `create_action_with_audit`, `complete_action`, and `fail_action(idempotency_key, status)`; action creation and completion each commit their ticket intent and audit update atomically, while failure preserves the original operator reason.

- [x] Write `test_retry_after_provider_success_does_not_duplicate_write`, `test_provider_failure_preserves_review_without_blind_retry`, atomic rollback, blank-reason, cross-call key mismatch, and no-close-route tests; expect FAIL before implementation.
- [x] Validate stripped `note` length 1–4000, `reason` length 1–500, and header key length 1–255. Compute `operator:work-note:<header>` or `operator:escalation:<header>` and reject reuse with a different call, ticket, action, or operator.
- [x] Implement `[dda-operator:<key>]` markers while preserving baseline work notes. Existing completed keys return their original result; pending/failed keys re-read the ticket and complete an already-applied marked write or enter review on conflict.
- [x] Implement CSRF-protected `POST /api/operator/tickets/{ticket_id}/work-notes` and `/escalations` with `WorkNoteInput(call_id, note, reason)` and `EscalationInput(call_id, reason)`, all with `extra="forbid"` and required `Idempotency-Key`.
- [x] Regenerate OpenAPI and the typed client. Run both test files, migration checks, Ruff, mypy, and semgrep after staging; expect PASS and no close operation.
- [x] Commit `feat: add audited operator ticket actions`.
- [x] Review follow-up: the computed `operator:work-note:<header>` / `operator:escalation:<header>` keys reach 274/275 characters, so raw headers near the approved 1–255 maximum failed against the VARCHAR(255) persistence columns. Widened both `ticket_actions.idempotency_key` and `operator_audit_events.idempotency_key` to VARCHAR(275) in the SQLModel definitions and in migration `e8b3f1a9c2d4` (down_revision `c7a1f4a2b9d3`), retained the defensive computed-key guard at 275, and added maximum-length-header regression tests to both Task 5 test modules. The approved raw header range 1–255 is unchanged; persistence was widened, not the contract narrowed.

## Task 6: Add the bilingual frontend shell and session flow

**Files:**
- Create: `apps/web/src/operator/i18n.tsx`, `session.ts`, `api.ts`, `components/operator-shell.tsx`, `components/synthetic-banner.tsx`.
- Create: `apps/web/src/routes/_operator.tsx`, `apps/web/src/routes/operator/sign-in.tsx`.
- Create (reviewer-requested audit): `apps/web/src/routes/_operator/operator/index.tsx` (Task 6 session-entry redirect; code unchanged in Task 7).
- Modify: `apps/web/src/routes/index.tsx` to redirect `/` to `/operator/calls`.
- Test: colocated `*.test.ts` and `*.test.tsx` files beside those modules.

**Interfaces:**
- Consumes: Task 3 session routes and Task 1 generated client conventions.
- Produces: `OperatorI18nProvider`, `useOperatorI18n()`, `operatorFetch(input: string, init?: RequestInit & { idempotencyKey?: string }) -> Promise<Response>`, `signIn(operatorId: string) -> Promise<OperatorSessionResponse>`, `signOut() -> Promise<void>`, and `OperatorShell`.

- [x] Write tests for English/Arabic copy and direction, CSRF header injection, 401 redirect, synthetic banner, sign-in validation, and sign-out cookie clearing with redirect; expect FAIL before implementation.
- [x] Implement the provider with SSR-safe English default and browser persistence under `dda-operator-language`; set `<html lang>` and `dir` without hydration mismatches.
- [x] Implement same-origin generated-client calls with credentials, `x-operator-csrf` from the readable cookie, and global 401 handling. Store only display identity in `sessionStorage`; authorization remains server-side.
- [x] Implement the shell, synthetic banner, sign-in form defaulting to `synthetic-operator`, sign-out, and localized loading/error states.
- [x] Run `bunx nx run web:gen-routes`, colocated tests with `bunx nx run web:test`, `bunx tsc -p apps/web/tsconfig.json --noEmit`, and `bunx nx run web:check`; expect PASS.
- [x] Commit `feat: add operator web shell and bilingual session flow`.

## Task 7: Add the post-call queue page

**Files:**
- Create: `apps/web/src/routes/_operator/operator/calls/index.tsx`, `apps/web/src/components/call-queue.tsx`, `apps/web/src/operator/queries.ts`.
- Test: colocated queue and query tests.

**Interfaces:**
- Consumes: Task 4 `CallQueueFilter` and `CallQueueItem`, Task 6 `operatorFetch` and i18n.
- Produces: `callQueueQuery(filter)` with key `["operator", "calls", filter]` and the `/operator/calls` page.

- [x] Write tests for filter query keys, row rendering, detail links, loading/empty/error states, and Arabic direction; expect FAIL before implementation.
- [x] Implement review, language, and disposition filters using TanStack Query and the generated API types. Render only the approved queue fields and link each row with typed `$callId` params.
- [x] Run route generation, web tests, TypeScript, and `web:check`; expect PASS.
- [x] Commit `feat: add operator call queue`.

## Task 8: Add call detail and audited contact reveal

**Files:**
- Create: `apps/web/src/routes/_operator/operator/calls/$callId.tsx`, `apps/web/src/components/call-detail.tsx`, `contact-reveal.tsx`.
- Modify: `apps/web/src/operator/queries.ts`.
- Test: colocated detail and contact-reveal tests.

**Interfaces:**
- Consumes: Task 4 `CallDetail` and `ContactDetails`, Task 6 session/i18n helpers.
- Produces: `callDetailQuery(callId: string)` and `contactRevealMutation(callId: string)` plus the `/operator/calls/$callId` page.

- [x] Write `test_arabic_layout_and_untrusted_text_are_safe`, initial-contact-exclusion, reveal-success, reveal-failure, delivery-timeline, and `test_stale_detail_offers_refresh_without_overwrite` tests; expect FAIL before implementation.
- [x] Render summary, tickets, consent, and delivery as text with no HTML injection. Show full contact details only after the audited mutation succeeds; never place them in the initial query payload or logs. Offer an explicit refresh on stale detail without silently overwriting newer data.
- [x] Run route generation, web tests, TypeScript, and `web:check`; expect PASS.
- [x] Commit `feat: add operator call detail and contact reveal`.

## Task 9: Add operator ticket-action forms

**Files:**
- Create: `apps/web/src/components/ticket-actions.tsx`, `apps/web/src/operator/actions.ts`.
- Modify: `apps/web/src/routes/_operator/operator/calls/$callId.tsx`.
- Test: colocated action tests.

**Interfaces:**
- Consumes: Task 5 `OperatorActionResult`, Task 6 `operatorFetch`, Task 8 detail view.
- Produces: `OperatorWorkNoteInput { callId: string; ticketId: string; note: string; reason: string; idempotencyKey: string }`, `OperatorEscalationInput { callId: string; ticketId: string; reason: string; idempotencyKey: string }`, `addWorkNote(input: OperatorWorkNoteInput) -> Promise<OperatorActionResult>`, and `escalateTicket(input: OperatorEscalationInput) -> Promise<OperatorActionResult>`.

- [x] Write tests for required note/reason, pending duplicate prevention, stable key on retry, success reset, failed/review rendering, Arabic labels, and absence of a close action; expect FAIL before implementation.
- [x] Generate one `crypto.randomUUID()` key per intended action. Disable inputs while pending, retain the same key after an uncertain failure, and generate a fresh key only after confirmed success or a deliberately new action.
- [x] Run route generation, web tests, TypeScript, and `web:check`; expect PASS.
- [x] Commit `feat: add operator ticket action forms`.

## Task 10: Add synthetic demo data and run full verification

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/operator/demo.py` with executable module entry point.
- Create: `apps/api/tests/test_operator_demo.py`, `packages/py/dda-call-center/tests/test_operator_demo.py`, `apps/web/src/operator/accessibility.test.tsx`.
- Modify: `README.md`, `apps/web/.env.example`.

**Interfaces:**
- Consumes: all earlier repository, read, session, and action interfaces.
- Produces: `DemoSeedResult(call_ids: list[UUID], created: bool)` and `seed_operator_demo(session: AsyncSession, servicenow: ServiceNowGateway) -> DemoSeedResult`, idempotent across repeated runs, plus `python -m dda_call_center.operator.demo` using `DATABASE_URL`.

- [x] Write tests for repeated seed idempotency, English and Arabic calls, full synthetic contact reveal, delivery failure review, and `test_provider_failure_preserves_review_without_blind_retry`; expect FAIL before implementation.
- [x] Seed at least three synthetic post-call calls with identities, wrap-up results, outbox rows, notifications, ticket actions, survey data, and matching mock ServiceNow tickets. Use fixed synthetic UUIDs/keys so reruns update nothing and duplicate nothing.
- [x] Document loopback-only setup, `DATABASE_URL`, demo seeding, `mistral dev --filter web,api`, and sign-in with `synthetic-operator`. Set the gateway example to same-origin `VITE_API_URL=`; document the direct-API alternative separately.
- [x] Run an ASGI end-to-end test through sign-in, queue, detail, contact reveal, work note, escalation, repeated action key, and sign-out against disposable Postgres and mocked ServiceNow.
- [x] Run `apps/web/src/operator/accessibility.test.tsx` with keyboard labels, visible focus, Arabic direction, and text contrast of at least 4.5:1; expect PASS.
- [x] Run `bun run install-all`, `bunx nx run web:gen-routes`, `bunx nx run fastapi-tanstack-start:gen-types-check`, `bunx nx run web:test`, `bunx tsc -p apps/web/tsconfig.json --noEmit`, `bunx nx run web:check`, and `bun run check`.
- [x] With loopback `DDA_TEST_DATABASE_URL`, run `make verify` and `make eval`; run Alembic upgrade/check/downgrade/re-upgrade, Ruff, mypy, and semgrep after staging. Expect all existing and new checks to pass with coverage at least 81%.
- [x] Report web Docker build as NOT RUN under the approved prototype amendment. Inspect the complete diff and staged paths for secrets, then commit `feat: add synthetic operator demo and verification`.

**Task 10 execution notes:** the API-side test file is `apps/api/tests/test_operator_demo_routes.py`,
not `test_operator_demo.py`: pytest's prepend import mode cannot collect two same-basename modules
from `apps/api/tests` and `packages/py/dda-call-center/tests` (verified empirically; the same
collision drove the Task 3 `test_operator_session_routes.py` rename). `bun run check` and
`make verify` run with loopback `DDA_TEST_DATABASE_URL` exported: without it the live-Postgres
suites skip and the 81% coverage gate fails at baseline too (58.62% before this task). Measured
with the loopback URL: Python coverage 85.04% (5589/6572 lines and branches, floor 81%), web
coverage 95.78% (floor 56%), 714 pytest tests passed, 90 web tests passed, 20/20 eval cases at
average 1.000. Web Docker build: NOT RUN (approved prototype amendment; `dockerd` unavailable).

## Final Review and Delivery

- [ ] Run a fresh whole-branch reviewer against the amended spec and this plan; fix findings with focused commits and independent re-review.
- [ ] Inspect `git status`, the complete diff, generated files, and staged paths for secrets or unrelated changes.
- [ ] Push `vibe/dda-operator-webui-c9bf98` and update draft PR #4 with exact verification results and the web Docker NOT RUN limitation.
- [ ] Do not deploy, expose a public listener, use real credentials or citizen data, or start a production pilot without separate explicit approval.
