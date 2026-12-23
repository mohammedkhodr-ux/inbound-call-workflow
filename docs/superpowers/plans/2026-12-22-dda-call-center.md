# DDA Call Center Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a tested bilingual DDA call-center pilot with Genesys intake, UAEPASS OIDC, native Mistral Voice Agent tools, ServiceNow context, consent-safe ticket closure, and email/SMS follow-up.

**Architecture:** A FastAPI/Postgres Mistral App owns identity, call state, webhooks, and external credentials. A saved Mistral Voice Agent accesses only approved server-side Call API operations. A durable workflow handles post-call summarization, consent verification, ticket actions, and notifications.

**Tech Stack:** Python 3.12, FastAPI, Pydantic 2, SQLAlchemy 2, Alembic, Postgres 17, `mistralai-workflows>=3.10`, Mistral Voice Agents, PyJWT with crypto/JWKS support, pytest, Ruff, and mypy.

**Spec:** `docs/brainstorming/specs/2026-12-22-dda-call-center-design.md`

**Execution:** Subagent-driven selected. The Superpowers subagent skill and named agent configurations are unavailable in this session, so fresh generic builder and reviewer subagents preserve the same task and review gates.

## Global Constraints

- Start from empty `main`; do not modify existing branches, PRs, or the active deployment.
- Use synthetic data and mocked external systems locally.
- Never commit or log credential values.
- Phone calls use server-side tools only.
- ANI alone never proves identity.
- The voice agent has no `close_ticket` tool.
- Ticket closure requires transcript-verified caller consent for the exact ticket.
- Sentiment affects tone only.
- Production telephony remains disabled until Mistral confirms Genesys call correlation.
- Production cutover requires separate explicit approval.
- Keep the approved Testing capability and its 81% coverage floor; run the full unfiltered suite with disposable live Postgres and never lower the floor or exclude failing tests.
- Docker image build remains required unless you explicitly approve an alternative verification scope.

## Review Focus

1. Spoofed or replayed webhooks must be rejected or deduplicated; Tasks 3, 5, and 9 pin invalid-signature and replay tests.
2. Unverified callers or stolen context tokens must receive no customer data; Tasks 3 and 6 pin authentication, expiry, reuse, and cross-call tests.
3. Ambiguous or model-invented closure consent must leave tickets open; Tasks 7, 8, and 9 pin declined-consent, tool-allowlist, and transcript tests.
4. Malicious ServiceNow text must remain data, never instructions; Tasks 7 and 8 pin prompt-injection fixtures.
5. Retried webhooks and notifications must not duplicate side effects; Tasks 2, 9, and 10 pin idempotency tests.

## Task 1: Scaffold the application and verification baseline

**Files:**
- Create through `mistral init`: scaffold-owned root files, `apps/api`, `apps/worker`, `AGENTS.md`, and `.agents/skills/`.
- Create or modify: the scaffold-owned health test, CI, environment example, Makefile, and container files.
- Modify: this plan, replacing later `src/dda_call_center` paths with the actual scaffold module roots before Task 2; interfaces and scope stay unchanged.

**Interfaces:**
- Consumes: none.
- Produces: `Settings.from_env() -> Settings` and `create_app(settings: Settings) -> FastAPI`, placed according to the scaffold's conventions.

- [x] Run `mistral init . --caps mistralai-capabilities/backend/fastapi,mistralai-capabilities/backend/workflows,mistralai-capabilities/database/postgres,mistralai-capabilities/deployment/apps --workspace 'Main workspace' --yes --json --strict --no-git`; if `--strict` reports unfinished steps, follow its output and run `mistral apps install`.
- [x] Read the scaffold's `AGENTS.md` and applicable `.agents/skills/` instructions, then update only the later task file locations in this plan to the actual module roots.
- [x] Write the scaffold-located health test asserting `GET /health` returns 200 and `{"status": "ok"}`, and that settings errors never include secret values.
- [x] Run the health test before implementing the route; expect FAIL because the app factory or route does not exist.
- [x] Implement the settings, health route, CI, and container baseline in the scaffold-owned files.
- [x] Run the health test, `ruff check .`, `mypy` on the Python module roots, and the scaffold's own check command; expect PASS.
- [x] Commit the scaffold and plan path update with `chore: scaffold DDA call center app`.

**Scaffold module-root mapping (fixed in Task 1; later tasks keep their interfaces and scope):**

- Shared domain code (this plan's `src/dda_call_center/`): `packages/py/dda-call-center/src/dda_call_center/` — the app-owned shared package (import name `dda_call_center`), picked up by the `packages/py/*` workspace glob. Each app adds it as a dependency in the first task that imports it: `bash tools/uv.sh add --package <member> dda-call-center`.
- HTTP route modules (this plan's `src/dda_call_center/api/`): `apps/api/src/api/routers/dda/` — the scaffold's file-router tree. The `dda` group declares `segment = ""` so URLs match the spec exactly (`/health`, `/webhooks/genesys`, `/webhooks/mistral`, `/auth/uaepass/callback`, `/survey/{token}`) and `dependencies = ()`; the Call API route package declares `segment = "call-api"` to keep the spec's `/call-api/*` prefix.
- Workflow modules (this plan's `src/dda_call_center/workflows/`): `apps/worker/src/worker/workflows/` (auto-discovered by the worker).
- Table models: `packages/py/db/src/db/models/` (auto-discovered by the `db.models` loader, which feeds Alembic's `target_metadata`).
- Migrations (this plan's `alembic/versions/`): `packages/py/db/src/db/migrations/versions/`, created with `bunx nx run db:revision`.
- Settings: `packages/py/env/src/env/dda_call_center.py` (`Settings.from_env()`); app factory: `apps/api/src/api/dda/` (`create_app(settings)`).
- Tests live next to the owning module: `packages/py/dda-call-center/tests/` (domain services, adapters, security), `apps/api/tests/` (HTTP route tests), `apps/worker/tests/` (workflow tests), `packages/py/db/tests/` (persistence).

## Task 2: Add Postgres persistence and idempotency records

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/db.py`, `repositories.py`
- Create: `packages/py/db/src/db/models/dda_call_center.py` (table models) and `packages/py/dda-call-center/src/dda_call_center/models.py` (the shared DTOs)
- Create: `packages/py/db/src/db/migrations/versions/<revision>_dda_call_center_initial.py` (via `bunx nx run db:revision`)
- Create: `packages/py/dda-call-center/tests/test_repositories.py`

**Interfaces:**
- Consumes: `Settings` and `create_app` from Task 1.
- Produces: `CallRepository.create(call: CallCreate) -> CallRecord`, `get(call_id: UUID) -> CallRecord | None`, and `record_webhook(event: WebhookEventCreate) -> bool`.
- Produces the shared DTOs used by later tasks: `VerifiedIdentity`, `Ticket`, `TicketCreate`, `TicketUpdate`, `CallSession`, `CallSummary`, `ConsentEvidence`, `TranscriptTurn`, `DeliveryResult`, `EmailMessage`, and `SmsMessage`.

- [x] Write repository tests covering every spec entity and asserting duplicate `session_id + event` insertion returns `True` then `False`.
- [x] Run `pytest packages/py/dda-call-center/tests/test_repositories.py -q`; expect FAIL because models and repositories do not exist.
- [x] Implement SQLAlchemy models, Alembic migration, and repository methods.
- [x] Run the repository tests against disposable local Postgres; expect PASS.
- [x] Commit only Task 2 files with `feat: add call persistence and webhook idempotency`.

## Task 3: Implement security primitives

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/security.py`, `tokens.py`
- Create: `packages/py/dda-call-center/tests/test_security.py`, `tests/test_tokens.py`

**Interfaces:**
- Consumes: persistence interfaces from Task 2.
- Produces: `verify_hmac_sha256(raw_body: bytes, secret: str, header: str) -> bool`, `create_oidc_state(call_id: UUID) -> OIDCState`, `validate_oidc_callback(callback: OIDCCallback, stored: OIDCState) -> None`, `issue_context_token(call_id: UUID) -> str`, `consume_context_token(token: str) -> CallSession`, `sign_survey_token(call_id: UUID) -> str`, and `verify_survey_token(token: str) -> UUID`.

- [x] Write tests asserting one-byte body changes invalidate HMAC; state replay, nonce mismatch, expiry, and token reuse fail; only token hashes persist.
- [x] Run `pytest packages/py/dda-call-center/tests/test_security.py packages/py/dda-call-center/tests/test_tokens.py -q`; expect FAIL.
- [x] Implement raw-body HMAC, OIDC state/nonce/PKCE, hashed single-use context tokens, call sessions, and signed survey tokens.
- [x] Run both test files; expect PASS.
- [x] Commit only Task 3 files with `feat: add webhook OIDC and token security`.

## Task 4: Define external adapter contracts and mocks

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/adapters/base.py`, `adapters/mocks.py`
- Create: `packages/py/dda-call-center/tests/test_adapters.py`

**Interfaces:**
- Consumes: models from Task 2.
- Produces: `UaePassGateway.exchange_code(code: str, verifier: str, redirect_uri: str) -> OIDCTokenResult` and `validate_identity(token: OIDCTokenResult, expected: OIDCIdentityExpectation) -> VerifiedIdentity`; `ServiceNowGateway.list_tickets(subject: str) -> list[Ticket]`, `get_ticket(ticket_id: str) -> Ticket`, `create_ticket(request: TicketCreate) -> Ticket`, `update_ticket(ticket_id: str, request: TicketUpdate) -> Ticket`, `escalate_ticket(ticket_id: str, reason: str) -> Ticket`, and `close_ticket(ticket_id: str, notes: str, expected_state: str) -> Ticket`; `NotificationGateway.send_email(message: EmailMessage, idempotency_key: str) -> DeliveryResult` and `send_sms(message: SmsMessage, idempotency_key: str) -> DeliveryResult`; `MistralGateway.get_transcript(session_id: str) -> list[TranscriptTurn]`.

- [x] Write tests proving mocks record calls, inject failures, and perform no real network requests.
- [x] Run `pytest packages/py/dda-call-center/tests/test_adapters.py -q`; expect FAIL.
- [x] Implement the protocols and configurable mocks using the shared Task 2 DTOs.
- [x] Run `pytest packages/py/dda-call-center/tests/test_adapters.py -q`; expect PASS.
- [x] Commit only Task 4 files with `test: add external adapter contracts and mocks`.

## Task 5: Implement Genesys intake and UAEPASS authentication

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/services/calls.py`, `services/authentication.py`, `services/oidc_state_store.py`
- Create: `apps/api/src/api/routers/dda/webhooks.py`, `routers/dda/auth.py`
- Create: `packages/py/dda-call-center/src/dda_call_center/adapters/genesys.py`, `adapters/uaepass.py`
- Modify: `packages/py/dda-call-center/src/dda_call_center/models.py`, `security.py`, `adapters/base.py`, `adapters/mocks.py`
- Modify: `packages/py/db/src/db/models/dda_call_center.py` and the Task 5 Alembic revision in `packages/py/db/src/db/migrations/versions/` for `oidc_states`, claim fields, and one active state per call.
- Modify: `packages/py/env/src/env/dda_call_center.py`, `.env.example`, `apps/api/pyproject.toml`, and `uv.lock` for the absolute callback configuration, shared package, and PyJWT/JWKS dependency.
- Create: `apps/api/tests/test_call_intake.py`, `tests/test_authentication.py`, `packages/py/dda-call-center/tests/test_oidc_state_store.py`
- Modify: `packages/py/dda-call-center/tests/test_adapters.py`, `tests/test_security.py`

**Interfaces:**
- Consumes: persistence and gateway interfaces from Tasks 2–4.
- Supersedes Task 3's `validate_oidc_callback` and any browser-supplied nonce, verifier, or redirect-uri fields; update the old primitive and tests rather than leaving a second callback path.
- Produces: `start_call(event: GenesysCallEvent) -> CallRecord`, `begin_uaepass(call_id: UUID) -> AuthLink`, and `complete_uaepass(callback: OIDCCallback) -> VerifiedIdentity`; `OIDCCallback` contains only `code` and `state`.
- Produces: `OIDCStateRecord`, `OIDCStateClaim`, `OIDCTokenResult`, and `OIDCIdentityExpectation` shared DTOs.
- Produces: `OIDCStateStore.create(record: OIDCStateRecord) -> None`, `claim_valid(callback: OIDCCallback) -> OIDCStateClaim`, `finalize(claim: OIDCStateClaim, identity: VerifiedIdentity) -> VerifiedIdentity`, and `release(claim: OIDCStateClaim) -> None`. Claim atomically selects an unconsumed, unexpired row with a short claim expiry; finalize conditionally consumes that claim and inserts identity in one transaction; release makes provider/validation failures retryable and claim expiry recovers interrupted workers.
- Produces: `UaePassGateway.exchange_code(code: str, verifier: str, redirect_uri: str) -> OIDCTokenResult` and `validate_identity(token: OIDCTokenResult, expected: OIDCIdentityExpectation) -> VerifiedIdentity`, using an established JWT/JWKS library for signature, issuer, audience, expiry, and stored-nonce validation.

- [x] Write tests proving the callback accepts only `code`/`state` and rejects verifier, nonce, or redirect-uri query inputs; ID token signature/issuer/audience/expiry/nonce failures and userinfo `sub` mismatch never persist identity.
- [x] Write tests proving provider/validation failure releases the claim for retry, concurrent claims allow one winner, finalize is atomic, claim expiry recovers interruption, and cross-instance replay fails.
- [x] Write tests proving sequential and concurrent Genesys retries create no additional OIDC state or SMS, only one active state exists per call, verified identity cannot be replaced, and ANI alone never authenticates.
- [x] Run `pytest apps/api/tests/test_call_intake.py apps/api/tests/test_authentication.py packages/py/dda-call-center/tests/test_oidc_state_store.py packages/py/dda-call-center/tests/test_adapters.py packages/py/dda-call-center/tests/test_security.py -q`; expect FAIL before the corrections.
- [x] Implement the standard server-side OIDC flow, atomic claim/finalize/release store and migration, pre-side-effect Genesys deduplication, and environment-configured adapters with injectable transport. Require an absolute registered `OIDC_REDIRECT_URI`; relative defaults and browser-supplied verifier/nonce/redirect values are invalid.
- [x] Run all listed tests against disposable Postgres, then migration checks, Ruff, mypy, and affected scaffold checks; expect PASS.
- [x] Commit only the Task 5 correction files with `fix: harden UAEPASS callback and webhook dedup`.

## Task 6: Implement call-context exchange and the Call API

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/services/context.py`
- Create: `apps/api/src/api/routers/dda/call_api/` (route package; `__init__.py` declares `segment = "call-api"`)
- Create: `openapi/call-api.yaml`
- Create: `apps/api/tests/test_context.py`, `tests/test_call_api.py`

**Interfaces:**
- Consumes: authentication, token, persistence, and ServiceNow gateway interfaces from Tasks 2–5.
- Produces: `exchange_context(token: str) -> CallContext` and `require_call_session(session_id: str, action: CallAction) -> CallRecord`; `CallContext` contains `call_session_id`, minimum identity fields, tickets, sentiment, and allowed actions.

- [x] Write tests asserting tokens work once, later operations require `call_session_id`, expired sessions and cross-call access return 403, and unauthenticated callers receive no data.
- [x] Run `pytest apps/api/tests/test_context.py apps/api/tests/test_call_api.py -q`; expect FAIL.
- [x] Implement context exchange, per-action authorization, Call API routes, and the OpenAPI allowlist without a close operation.
- [x] Run both test files and validate `openapi/call-api.yaml`; expect PASS.
- [x] Commit only Task 6 files with `feat: add authorized call context API`.

## Task 7: Implement ServiceNow context and ticket actions

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/adapters/servicenow.py`, `services/tickets.py`, `services/sentiment.py`
- Create: `packages/py/dda-call-center/tests/test_servicenow.py`, `tests/test_tickets.py`

**Interfaces:**
- Consumes: gateway DTOs and call-session authorization from Tasks 4 and 6, plus the shared `CallSummary` and `ConsentEvidence` DTOs from Task 2.
- Produces: `TicketService.list_context(identity: VerifiedIdentity) -> TicketContext`, `create(request: TicketCreate, session: CallSession) -> Ticket`, `update(ticket_id: str, request: TicketUpdate, session: CallSession) -> Ticket`, `escalate(ticket_id: str, reason: str, session: CallSession) -> Ticket`, and `close_with_consent(ticket_id: str, evidence: ConsentEvidence | None, summary: CallSummary, *, identity: VerifiedIdentity) -> Ticket`. The required identity enforces ownership; missing evidence fails closed.

- [x] Write tests for field mapping, sentiment-field preference, fallback classification, prompt-injection text remaining data, ambiguous/declined consent raising `ConsentRequired`, and closure checking ticket identity and expected state.
- [x] Run `pytest packages/py/dda-call-center/tests/test_servicenow.py packages/py/dda-call-center/tests/test_tickets.py -q`; expect FAIL.
- [x] Implement the ServiceNow HTTP adapter, context service, sentiment service, and guarded ticket actions.
- [x] Run both test files; expect PASS.
- [x] Commit only Task 7 files with `feat: add ServiceNow context and guarded ticket actions`.

## Task 8: Add bilingual voice-agent configuration

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/voice/prompts.py`, `voice/agent_config.py`, `voice/tools.py`
- Create: `packages/py/dda-call-center/tests/test_voice_config.py`, `tests/test_prompts.py`

**Interfaces:**
- Consumes: Call API allowlist and ticket/context DTOs from Tasks 6 and 7.
- Produces: `build_agent_config(language: Language) -> VoiceAgentConfig`, `render_prompt(key: PromptKey, language: Language, **context: object) -> str`, and `CALL_API_TOOL_NAMES` exactly matching the spec allowlist.

- [x] Write tests for Arabic/English copy, short voice turns, one question at a time, no markdown, server-side tools only, `transfer_call` and `hang_up` present, and `close_ticket` absent.
- [x] Run `pytest packages/py/dda-call-center/tests/test_voice_config.py packages/py/dda-call-center/tests/test_prompts.py -q`; expect FAIL.
- [x] Implement localized prompts, tool declarations, and saved-agent configuration with untrusted ticket text delimited as data.
- [x] Run both test files; expect PASS. Do not deploy or create a Studio agent in this task.
- [x] Commit only Task 8 files with `feat: add bilingual voice agent configuration`.

## Task 9: Implement Mistral webhooks and durable wrap-up

**Files:**
- Modify: `apps/api/src/api/routers/dda/webhooks.py`
- Create: `packages/py/dda-call-center/src/dda_call_center/services/consent.py`, `services/wrapup.py`, `services/outbox.py`, `services/reconciler.py`
- Create: `apps/worker/src/worker/workflows/wrapup.py`, `apps/worker/src/worker/entrypoints/reconciler.py`
- Create: `packages/py/dda-call-center/src/dda_call_center/adapters/mistral.py`
- Modify: `packages/py/dda-call-center/src/dda_call_center/models.py`, `repositories.py`, `adapters/base.py`, `adapters/mocks.py`, `adapters/genesys.py`, `adapters/servicenow.py`, `services/tickets.py`
- Modify: `packages/py/db/src/db/models/dda_call_center.py` and add an Alembic revision in `packages/py/db/src/db/migrations/versions/` for `wrapup_outbox` and ticket-intent recovery fields.
- Create: `packages/py/dda-call-center/tests/test_consent.py`, `test_outbox.py`, `test_reconciler.py`, `test_ticket_recovery.py`
- Create or modify: `apps/worker/tests/test_wrapup.py`, `apps/worker/tests/test_reconciler.py`, `apps/api/tests/test_mistral_webhook.py`

**Interfaces:**
- Consumes: security, persistence, Mistral gateway, ticket service, and summary DTOs from Tasks 2–7.
- Produces: `handle_mistral_webhook(raw_body: bytes, signature: str) -> AcceptedWebhook`, `evaluate_closure_consent(transcript: list[TranscriptTurn], ticket_id: str) -> ConsentEvidence | None`, `summarize_call(call: CallRecord, transcript: list[TranscriptTurn]) -> CallSummary`, and `run_wrapup(call_id: UUID) -> WrapupResult`.
- Produces: `WrapupOutboxRepository.enqueue_webhook(event: WebhookEventCreate, call_id: UUID) -> bool`, atomically inserting the dedup record and outbox row; `claim_next(now: datetime) -> WrapupOutboxClaim | None`, `mark_started(claim: WrapupOutboxClaim, execution_id: str) -> None`, `complete(claim: WrapupOutboxClaim) -> None`, and `release(claim: WrapupOutboxClaim, retryable: bool) -> None` with expiring leases.
- Produces: `WrapupReconciler.reconcile_once() -> ReconcileResult`, which claims pending/expired rows, starts or queries deterministic `dda-wrapup-<call_id>` executions without duplication, persists result and disposition intent, reconciles Genesys delivery, and marks the outbox row complete only after result and delivery status persist; bounded permanent failures move to a value-free failed/review state without losing the result. The reconciler is an internal worker entrypoint with no public listener.
- Produces: `GenesysGateway.get_disposition(conversation_id: str) -> GenesysDisposition | None` and `send_disposition(disposition: GenesysDisposition, idempotency_key: str) -> DeliveryResult`, with provider re-read before retry and delivery status in `notifications`.
- Extends Task 7 ticket methods with optional keyword-only `idempotency_key`: persist a pending intent before writing, embed the stable correlation marker in existing reason/work-notes/close-notes fields, and re-read ServiceNow before retry so an already-applied action completes without duplication and an uncertain state goes to review.

- [x] Retain tests for raw-body HMAC, duplicate `call_ended`, exact-ticket English/Arabic consent, ambiguous/silent/missing-transcript cases, grounded summaries, closure notes, and non-closure outcomes leaving tickets open.
- [x] Add crash-window tests for outbox commit before workflow start, workflow start before started-mark persistence, ticket side effect before intent completion, and Genesys provider success before delivery-status persistence; retries must recover without duplicate workflow execution, notes, closure, escalation, or disposition.
- [x] Add lease-expiry, stale-claim, deterministic-execution, provider re-read, and uncertain-state review tests, plus sequential and concurrent duplicate-webhook tests.
- [x] Run `pytest packages/py/dda-call-center/tests/test_consent.py packages/py/dda-call-center/tests/test_outbox.py packages/py/dda-call-center/tests/test_reconciler.py packages/py/dda-call-center/tests/test_ticket_recovery.py apps/worker/tests/test_wrapup.py apps/worker/tests/test_reconciler.py apps/api/tests/test_mistral_webhook.py -q`; expect FAIL before the corrections.
- [x] Implement the transactional outbox, internal reconciler, deterministic workflow recovery, ticket-intent reconciliation, and durable Genesys disposition delivery while preserving the consent and ownership guards.
- [x] Run all listed tests against disposable Postgres, real in-process Temporal tests with determinism checks, migration checks, Ruff, mypy, semgrep, and affected scaffold checks using the pinned Bun toolchain; expect PASS.
- [x] Commit only the Task 9 correction files with `fix: make call wrap-up crash recoverable`.

## Task 10: Add notifications and feedback survey

**Files:**
- Create: `packages/py/dda-call-center/src/dda_call_center/adapters/notifications.py`, `services/notifications.py`
- Create: `apps/api/src/api/routers/dda/survey.py`
- Create: `packages/py/dda-call-center/src/dda_call_center/templates/email.py`, `templates/sms.py`
- Create: `packages/py/dda-call-center/tests/test_notifications.py`, `apps/api/tests/test_survey.py`, `apps/worker/tests/test_notification_integration.py`
- Modify: `apps/api/src/api/routers/dda/__init__.py` to use the scaffold's actual survey registration/discovery mechanism and remove any inert registration metadata.
- Modify: `packages/py/dda-call-center/src/dda_call_center/services/wrapup.py`, `services/reconciler.py`, `apps/worker/src/worker/entrypoints/reconciler.py`, and `apps/worker/src/worker/entrypoints/worker.py` if needed to invoke `NotificationDispatcher` after Genesys disposition delivery and before outbox completion through the actual executable startup path.
- Modify: `packages/py/env/src/env/dda_call_center.py` and `.env.example` for the absolute production `SURVEY_BASE_URL`.

**Interfaces:**
- Consumes: notification gateway, survey tokens, persistence, `CallSummary`, and Task 9 `NotificationDispatcher` from Tasks 2–4 and 9.
- Produces: `send_call_notifications(call_id: UUID, summary: CallSummary, survey_url: str) -> list[DeliveryResult]` and `submit_survey(token: str, rating: int, comment: str | None) -> SurveyResponse`.
- Produces: `build_notification_service(settings: Settings, store: NotificationStore, email: NotificationGateway, sms: NotificationGateway) -> NotificationService`, using a validated absolute `SURVEY_BASE_URL` and the existing signed-token service.
- The reconciler invokes `NotificationDispatcher.dispatch` after Genesys disposition delivery and before outbox completion; terminal notification states persist, while pending/read-back-review and bounded permanent failures follow the Task 9 failed/review rules without blind resend.
- The executable production startup constructs or registers `build_production_reconciler`; defining the factory without calling it is insufficient. Test-only injection may use a separate explicit path, while missing production configuration fails closed with a value-free error.

- [x] Retain tests for localized content, missing channels, retry idempotency, provider crash recovery, invalid/expired tokens, rating bounds, and one response per call.
- [x] Add route-level tests proving `GET` and `POST /survey/{token}` work through the scaffold's actual served route mechanism, not merely through metadata declarations.
- [x] Add a startup acceptance test proving the executable production path constructs or registers the production reconciler and reaches notification dispatch; missing production configuration must fail closed rather than fall back to an unconfigured reconciler.
- [x] Add an end-to-end reconciler test proving Genesys disposition precedes email/SMS dispatch, outbox completion follows persisted delivery states, retries do not duplicate messages, and the delivered survey link works through the registered route.
- [x] Add production-settings tests proving missing/relative `SURVEY_BASE_URL` fails closed and a synthetic absolute HTTPS base URL produces the expected signed link.
- [x] Run `pytest packages/py/dda-call-center/tests/test_notifications.py apps/api/tests/test_survey.py apps/worker/tests/test_notification_integration.py -q`; expect FAIL before the wiring corrections.
- [x] Implement router registration, production settings/composition wiring, and reconciler dispatch while preserving the notification recovery and survey validation behavior.
- [x] Run all listed tests, related wrap-up/reconciler suites, Ruff, mypy, semgrep, and affected scaffold checks using the pinned Bun toolchain; expect PASS.
- [x] Commit only the Task 10 correction files with `fix: connect production reconciler startup`.

## Task 11: Add synthetic end-to-end tests, evaluations, and pilot documentation

**Files:**
- Create: `apps/api/tests/test_call_flow.py`, `evals/models.py`, `evals/call_center_cases.jsonl`, `evals/rubrics.md`
- Create: `docs/deployment.md`, `genesys/architect-flow.md`
- Modify: `README.md`, `.env.example`, `Makefile`, and this plan to record the approved verification scope.
- Modify: DDA route modules reported by `gen-openapi --check` only to add missing OpenAPI descriptions; no route behavior changes.

**Interfaces:**
- Consumes: all earlier public interfaces.
- Produces: `EvalCase` and `CallResult` in `evals/models.py`, `run_synthetic_call(case: EvalCase) -> CallResult`, and the verification/evaluation entry points.

- [x] Write exactly 20 synthetic cases with at least seven adversarial traps and complete Arabic/English happy paths.
- [x] Run `pytest apps/api/tests/test_call_flow.py -q`; expect FAIL before the harness is complete. (FAIL evidence preserved: collection error "file or directory not found", pytest exit 4, before any harness file existed; 22 passed after implementation.)
- [x] Implement the synthetic harness, evaluation rubrics, deployment runbook, Genesys contract, and verification targets without real network calls. Document ServiceNow `sys_id` URL semantics, JWKS rotation handling, the real Genesys transfer destination, and built-in phone-tool versus Call API name-collision behavior as integration-pilot prerequisites, and add the missing whole-app OpenAPI route descriptions.
- [x] Run `bun run install-all` and confirm the package.json-pinned Bun toolchain is used. (Confirmed: install.sh used bun 1.4.4 from the packageManager pin while 1.4.0 was on PATH.)
- [x] Run `make verify`, covering full pytest, Ruff, mypy, OpenAPI validation, and scaffold checks; expect PASS. The user explicitly approved omitting only the Docker build smoke because this unprivileged sandbox cannot start `dockerd` and has no rootless tooling; report Docker as NOT RUN rather than lowering or excluding any other check. (PASS: 640 passed unfiltered, Ruff clean, mypy clean, gen-openapi --check clean, bun run check green including the 81% coverage gate at 85.28%; Docker build smoke NOT RUN.)
- [x] Commit only Task 11 files with `test: add call-center evaluation and pilot runbook`.

## Final Review and Delivery

- [ ] Run a fresh whole-branch reviewer against the spec and plan; fix in-scope findings with focused commits.
- [ ] Inspect `git status`, the complete diff, and staged paths for secrets or unrelated files.
- [ ] Push `vibe/dda-call-center-c9bf98` and update draft PR #3 with verified commands and remaining external prerequisites.
- [ ] Do not deploy, create credentials, enable telephony, or run a production pilot without the required user actions and explicit approval.
