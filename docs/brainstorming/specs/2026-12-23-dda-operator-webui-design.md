# DDA operator web UI prototype design

- **Date:** 2026-12-23
- **Status:** Approved design; specification review pending
- **Branch:** `vibe/dda-operator-webui-c9bf98`
- **Base:** `vibe/dda-call-center-c9bf98` at `85a1a9e257417d291014ac933f39691b2357719f`
- **Related specification:** `docs/brainstorming/specs/2026-12-22-dda-call-center-design.md`

## 1. Problem statement and success criteria

### TL;DR

Build an integrated synthetic operator console for reviewing completed DDA calls. A React frontend and same-origin FastAPI operator API will expose post-call context, audited contact reveals, and reason-required ServiceNow notes and escalation through mocked providers.

### Context and scope

The call-center application currently provides telephony, API, worker, database, and survey surfaces. It intentionally has no customer or agent dashboard. This separate prototype adds an operator web UI without changing draft PR #3 or the existing voice-agent Call API. It is an approved exception for a synthetic prototype only; it does not revise the original pilot's production scope.

The primary user is a DDA call-center operator reviewing completed calls. The first release is a synthetic demo with no real citizen data, real identity provider, or real ServiceNow system.

### Goals

- Provide a filterable post-call queue and a detailed call-review view.
- Support English and Arabic, including a complete right-to-left Arabic layout.
- Allow operators to reveal full synthetic contact details through a separate audited action.
- Show grounded summaries, ticket state, consent evidence, and delivery status.
- Allow reason-required work notes and escalation with stable idempotency and append-only audit events.
- Preserve every existing security boundary and verification gate.

### Non-goals

- Production citizen data or a production deployment.
- Live-call monitoring.
- Ticket closure, identity editing, or transcript editing.
- Sentiment-based eligibility, prioritization, or resolution decisions.
- Real DDA identity, MFA, ServiceNow, or provider credentials.
- Changes to the existing voice-agent tool allowlist.

### Success criteria

- Operators can find a synthetic call, inspect its review context, reveal contact details with an audit event, and add a note or escalation with a reason.
- Initial queue and detail payloads contain no full contact details or voice-session credentials.
- Arabic and English workflows are keyboard accessible and render correctly in both text directions.
- No operator close-ticket route exists.
- Existing and new automated checks pass without lowering the coverage floor or excluding tests.

## 2. Operator workflow

### Call queue

Operators filter by review state, language, and disposition. Each row shows time, call ID, language, disposition, ticket count, delivery health, and review state. Full contact details are not present in queue responses.

### Call detail

The detail view contains:

- Grounded call summary.
- Ticket ID, subject, state, and informational sentiment.
- Consent evidence.
- Genesys, email, SMS, and survey delivery timeline.
- An explicit **Show contact details** action.
- **Add work note** and **Escalate ticket** actions.

Contact reveal and ticket actions require an operator session. Contact reveal writes an audit event. Work notes and escalation require a reason and write audit and pending-action records before the provider call.

### Wireframe

```text
DDA Operator                         Calls     [English | العربية]     Operator
[Synthetic demo]
[Review required] [Language] [Disposition]
Time       Call ID     Lang   Disposition   Tickets   Delivery   Review
10:42      call-101    EN     closed        1         Sent       Open
10:37      call-100    AR     review        2         SMS failed Required

Selected call: call-101
[Grounded summary] [Ticket] [Consent] [Delivery timeline]
[Show contact details]   [Add work note]   [Escalate ticket]
```

## 3. Architecture and components

```mermaid
flowchart TB
    UI[React operator console]
    API[FastAPI operator session and role check]
    DB[(Postgres read models and audit)]
    ACTIONS[Operator ticket service]
    SN[Injectable ServiceNow gateway]

    UI -->|Same-origin HTTPS| API
    API --> DB
    API --> ACTIONS
    ACTIONS --> DB
    ACTIONS --> SN
```

| Component | Responsibility |
|---|---|
| `apps/web` | `mistralai-capabilities/frontend/tanstack-start` 0.1.102 frontend using React, TypeScript, TanStack Query, and Tailwind, with bilingual rendering, queue and detail views, and accessible operator interactions. |
| FastAPI operator routes | Same-origin `/api/operator/*` endpoints, session and role validation, CSRF checks, explicit response DTOs. |
| Operator read models | Query existing call, wrap-up, ticket-action, notification, and survey records, and read ticket projections through `ServiceNowGateway` with bounded queue concurrency, without exposing internal credentials. |
| `operator_audit_events` | Append-only record of contact reveals and operator ticket actions. |
| Operator ticket service | Validate reason and role, persist pending action and audit intent, invoke the gateway with a stable idempotency key, and persist the result. |
| ServiceNow gateway | Existing injectable boundary; the synthetic demo uses the in-memory mock. |

The supported Mistral Apps web module and local gateway serve the frontend, while FastAPI provides `/api/operator/*` through the same gateway origin. This approved amendment replaces the initial custom Vite and FastAPI-static-serving approach and follows the repository requirement to use installed capabilities rather than hand-assemble their wiring. A second approved normalization moved the operator prefix from `/operator/api/*` to `/api/operator/*` because the supported gateway reserves `/api` for FastAPI and `/` for the web module. The browser never calls the voice-agent Call API directly.

## 4. Frontend design

The frontend uses the `mistralai-capabilities/frontend/tanstack-start` 0.1.102 capability with React, TypeScript, TanStack Query, and Tailwind. The Mistral Apps web module and local gateway serve the application, and the auto-activated FastAPI integration supplies the typed API client and runtime base-URL configuration. The prototype has two routes:

- `/operator/calls`: queue, filters, and review state.
- `/operator/calls/{call_id}`: detail, contact reveal, delivery timeline, and ticket actions.

The UI includes loading, empty, stale-data, provider-unavailable, pending, success, and failed/review states. Controls are keyboard operable, labelled, and visibly focused. Color is not the only status indicator.

A language selector switches all operator copy between English and Arabic. Arabic uses `dir="rtl"` and mirrored navigation where appropriate. Ticket text, summaries, and consent evidence always render as untrusted text; the frontend does not inject HTML.

## 5. Operator API contracts

All routes except `POST /api/operator/session` require a valid operator session and role. Mutating routes require CSRF protection. Ticket mutations require an `Idempotency-Key` header.

| Method and path | Purpose | Required input |
|---|---|---|
| `POST /api/operator/session` | Create a synthetic demo operator session and hashed server-side record. | Synthetic demo operator identity only. |
| `DELETE /api/operator/session` | Revoke the server-side operator session and clear the cookie. | None. |
| `GET /api/operator/calls` | List and filter the post-call queue. | Optional review, language, and disposition filters. |
| `GET /api/operator/calls/{call_id}` | Read call-review context without full contact details. | Call ID. |
| `POST /api/operator/calls/{call_id}/contact-reveal` | Return full synthetic contact details and append an audit event. | Call ID. |
| `POST /api/operator/tickets/{ticket_id}/work-notes` | Add a ServiceNow work note. | `call_id`, non-empty `note`, non-empty `reason`, idempotency key. |
| `POST /api/operator/tickets/{ticket_id}/escalations` | Escalate a ticket. | `call_id`, non-empty `reason`, idempotency key. |

There is no operator close-ticket route.

### Queue item shape

```json
{
  "call_id": "synthetic-call-id",
  "created_at": "2026-12-23T10:42:00Z",
  "language": "en",
  "disposition": "closed",
  "ticket_count": 1,
  "delivery_health": "sent",
  "review_state": "open"
}
```

### Call detail shape

```json
{
  "call_id": "synthetic-call-id",
  "language": "en",
  "summary": "caller: Synthetic grounded quote",
  "tickets": [
    {
      "ticket_id": "INC0000001",
      "subject": "Synthetic password reset",
      "state": "open",
      "sentiment": "negative"
    }
  ],
  "consent_evidence": {},
  "delivery": [],
  "review_state": "open"
}
```

Full name, email, and phone number appear only in the contact-reveal response. Browser DTOs exclude OIDC state, PKCE verifiers, nonces, context tokens, call-session IDs, webhook secrets, and provider credentials. Errors are value-free.

## 6. Data and audit model

Existing Postgres tables remain the source for calls, identities, wrap-up results, ticket actions, notifications, and survey responses. Ticket ID, subject, state, sentiment, and work notes are read through the existing `ServiceNowGateway`, using the mock in the demo; they are not duplicated into a snapshot table. Queue pages are bounded and ticket lookups use bounded concurrency. The prototype adds two tables.

### Operator sessions

| Field | Purpose |
|---|---|
| `id` | Session UUID. |
| `operator_id` | Synthetic operator identity. |
| `role` | Operator role checked on every secured route. |
| `session_token_hash` | SHA-256 hash of the random cookie token; unique, never the raw token. |
| `csrf_secret_hash` | SHA-256 hash of the random CSRF secret; never the raw secret. |
| `expires_at` | Session expiry timestamp. |
| `created_at` | Session creation time. |
| `revoked_at` | Revocation time, null while active. |

Sign-in creates a session record and returns the raw random token only in the HTTP-only cookie. Sign-out sets `revoked_at`. Every secured endpoint requires an unexpired, unrevoked record and validates the CSRF secret for mutations.

### Audit events

| Field | Purpose |
|---|---|
| `id` | Audit event UUID. |
| `operator_id` | Synthetic operator identity. |
| `action` | `contact_reveal`, `work_note`, or `escalation`. |
| `call_id` | Related call. |
| `ticket_id` | Related ticket for ticket actions. |
| `reason` | Operator-supplied reason for ticket actions. |
| `idempotency_key` | Stable key for ticket actions; unique when present. |
| `status` | Pending, completed, failed, or review. |
| `provider_reference` | Synthetic provider reference when available. |
| `created_at` | Append time. |

The application exposes insert and read operations only for audit events. Audit messages do not contain revealed contact values, raw tokens, credential material, or provider response bodies. Existing `ticket_actions` records hold provider intent and reconciliation state and link to the audit event through the idempotency key.

## 7. Security and privacy

- A visible **Synthetic demo** banner appears throughout the UI.
- Operators must sign in, including in the demo. Every operator endpoint validates the session and role on the server.
- Sessions use an HTTP-only, same-site cookie with expiry and a hashed server-side record. Sign-out revokes that record, and every secured endpoint checks expiry and revocation. Mutating requests require CSRF protection.
- Initial queue and detail responses contain no full contact details. Contact reveal is a separate audited endpoint.
- Work notes and escalation require operator identity and a non-empty reason. Audit and pending-action records are created before the provider write.
- Stable idempotency keys prevent duplicate ticket writes on retry. Uncertain outcomes remain visible for review.
- There is no close-ticket endpoint. Sentiment never changes eligibility, priority, or resolution.
- Audit events are append-only at the application boundary. Production use requires an independently protected audit store.
- Production use also requires DDA identity and MFA, a formal role matrix, retention and residency approval, and a separate security review.

## 8. Error handling

| Condition | Operator behavior |
|---|---|
| Invalid or expired session | Return to sign-in without exposing call data. |
| Missing role | Show a value-free authorization error. |
| Invalid CSRF token | Reject the mutation without side effects. |
| Empty queue | Show a localized empty state. |
| Stale call detail | Offer a refresh without overwriting newer data silently. |
| Provider unavailable | Preserve pending/review state and show a localized failure message. |
| Repeated action with the same key | Return the original result without another provider write. |
| Uncertain provider outcome | Require review rather than blindly retrying. |

## 9. Alternatives considered

| Approach | Trade-offs | Decision |
|---|---|---|
| Integrated synthetic application | Real frontend, operator APIs, Postgres, audit records, and mocked provider actions. Largest prototype but functional end to end. | Selected |
| Static HTML/CSS/JS prototype | Fast visual demo with simulated actions, but no real backend or persistent audit. | Rejected for the approved functional scope |
| Production operator console | Real identity, ServiceNow, citizen data, RBAC, and compliance. Requires separate security and deployment approval. | Deferred |

## 10. Tools and custom code

The prototype reuses the existing Mistral Apps FastAPI backend, Postgres persistence, domain models, and injectable ServiceNow gateway. The TanStack Start capability provides React, TypeScript, TanStack Query, and Tailwind for the new frontend, with the FastAPI integration auto-activating. No additional LLM or model is needed.

Approximately 70% of the prototype is new frontend and operator API code. Approximately 30% reuses existing persistence, security, and adapter boundaries. These are planning estimates, not measured results.

## 11. Evaluation and verification

- Frontend tests cover filters, language switching, RTL rendering, initial contact-data exclusion, required reasons, and action states.
- API tests cover session and role checks, CSRF rejection, audited contact reveals, append-only audits, idempotency, provider-failure recovery, explicit DTOs, and absence of a close-ticket route.
- Integration tests use disposable loopback Postgres and mocked ServiceNow only.
- Accessibility checks cover keyboard operation, labels, focus, contrast, and Arabic layout.
- The existing 651-test suite, 20-case evaluation, Ruff, mypy, OpenAPI, scaffold checks, and 81% coverage floor remain mandatory. New web checks are added rather than substituted.

## 12. Delivery and deployment

Implementation occurs on `vibe/dda-operator-webui-c9bf98`, based on the approved call-center HEAD. A separate draft PR will target `vibe/dda-call-center-c9bf98`, making the dependency explicit. Draft PR #3 remains untouched.

Local verification uses the Mistral local gateway and backing services with loopback-only listeners and synthetic data. The user approved a prototype-specific static-only amendment: all frontend, API, integration, OpenAPI, type, lint, and scaffold checks run, but the new web Docker build is reported as NOT RUN because `dockerd` is unavailable. It remains required before any real deployment. No public listener, tunnel, real credentials, deployment, or production cutover is approved.

## 13. Outstanding decisions

There are no blocking prototype decisions. Production identity provider, production role matrix, real ServiceNow integration, citizen-data retention, residency, and deployment topology are explicitly outside this prototype and require separate approval before production use.
