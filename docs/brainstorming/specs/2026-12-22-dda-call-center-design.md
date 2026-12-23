# Digital Dubai Authority call center design

- **Date:** 2026-12-22
- **Status:** Approved design; implementation specification review
- **Repository baseline:** empty `main` at `3208e499fb48717c7d1d06f6fb95dd8c4f61ee8b`

## 1. Goal and scope

Build a pilot in which a Dubai citizen calls Digital Dubai Authority (DDA) through Genesys, authenticates with UAEPASS, speaks to a bilingual Mistral Voice Agent, and receives help grounded in ServiceNow tickets and sentiment. After the call, the system applies the permitted ticket outcome and sends an email and SMS containing the call summary and a feedback survey link.

The first delivery is an implementation tested with mocked external systems, followed by an integration pilot on a test phone number and non-production ServiceNow. Production cutover is out of scope until the pilot and all external approval gates pass.

The existing `dda-inbound-call` deployment, remote branches, and pull requests are not modified.

### Approved decisions

- Start fresh from empty `main`; leave existing implementations untouched.
- Use native Mistral Voice Agent telephony over SIP.
- Use interactive UAEPASS OIDC through a single-use secure SMS link.
- Support Arabic and English voice prompts, email, SMS, and survey copy.
- Close a ServiceNow ticket only after the caller explicitly confirms resolution.
- Build and test with mocks now, then run a non-production integration pilot.
- Keep native production telephony behind a confirmation gate for secure Genesys-to-Mistral call correlation.

### Out of scope

- Outbound Mistral phone calls.
- A customer or agent dashboard in the first version.
- Automatic ticket closure based only on model intent or sentiment.
- Sentiment-based eligibility, prioritization, or resolution decisions.
- Production citizen data in local tests or evaluation datasets.

## 2. Approaches and decision

| Approach | Benefits | Costs and risks | Decision |
|---|---|---|---|
| Native Voice Agent, managed backend, durable workflow | Least custom telephony infrastructure; managed speech pipeline and durable wrap-up | Enterprise telephony required; phone calls support server-side tools only; Genesys call correlation must be confirmed | Selected |
| Custom Genesys AudioConnect/SIP bridge | Backend controls session creation, metadata, and client-side tools | More infrastructure, audio handling, security, and operations | Fallback only after an approved plan change |
| Chat-only Studio workflow | Fastest prototype | Does not provide real phone audio; client-side tools fail on phone calls | Rejected |

## 3. Architecture

### Components

1. **Genesys Cloud** owns the inbound number, IVR, signed call-event delivery, human queues, and SIP forwarding.
2. **DDA call app** is a Mistral App containing a FastAPI backend, Postgres, and a workflow worker. It owns call state, UAEPASS OIDC, webhook verification, integration adapters, and survey storage.
3. **DDA voice agent** is a saved Mistral Voice Agent with bilingual speech-to-text, language model, text-to-speech, turn-taking, `transfer_call`, and `hang_up` tools.
4. **DDA Call API HTTP connector** exposes a small set of server-side operations to the voice agent. The voice agent has no direct ServiceNow, UAEPASS, email, or SMS credentials.
5. **DDA wrap-up workflow** durably processes the final transcript, generates a structured summary, applies the permitted ticket outcome, sends notifications, and records delivery status.
6. **DDA external adapters** isolate Genesys, UAEPASS, ServiceNow, email, SMS, and survey implementations behind interfaces with mocked local implementations.

### Logical call flow

1. Genesys sends a signed call event containing `conversation_id`, ANI, and language to the app. The app verifies the signature and atomically records the provider/event before any authentication or SMS side effects; duplicates are acknowledged without repeating those effects. Genesys forwards audio to the Mistral SIP endpoint.
2. The app creates a short-lived OIDC state record tied to the backend `call_id` and sends a single-use HTTPS authentication link by SMS. Only one active state is allowed per call, and a new authentication flow cannot replace an already verified identity.
3. The caller approves in UAE PASS. The callback accepts only `code` and `state`. The app atomically claims a valid unconsumed state, exchanges the code server-side with the stored PKCE verifier and registered redirect URI, and validates the ID token's signature, issuer, audience, expiry, and stored nonce with an established JWT/JWKS library. It then marks the state consumed and stores the verified identity in one transaction. Provider or validation failure releases the claim for retry; claim expiry recovers interrupted workers. Any userinfo used must have a `sub` matching the validated ID token.
4. A Mistral-supported per-call context mechanism associates the voice session with a short-lived, single-use `call_context_token`. Production telephony remains blocked until Mistral confirms this Genesys mapping. Tests inject the token directly.
5. The voice agent exchanges the token once through `get_call_context`. The backend validates its hash, expiry, and call state, consumes it, and returns a short-lived `call_session_id` with only the minimum authorized caller context. Every subsequent Call API operation requires that session ID, and the backend revalidates expiry, call state, and action permission.
6. The backend retrieves ServiceNow tickets. It uses an existing sentiment field when present; otherwise it classifies recent ticket text with Mistral. Sentiment adjusts empathy and tone only.
7. The agent greets the caller in the selected language, acknowledges relevant open tickets, asks how it can help, and uses narrow tools to read, create, update, or escalate tickets.
8. When the request appears resolved, the agent asks a specific question such as whether to close the identified ticket. It records the caller's answer but has no unrestricted close operation.
9. Mistral sends a signed `call_ended` webhook. In one transaction, the app verifies the raw-body HMAC, deduplicates `session_id + event`, and writes a `wrapup_outbox` row. An internal reconciler claims pending or expired-lease rows and starts or queries the deterministic wrap-up execution, so a crash before or after enqueue remains recoverable.
10. The workflow obtains the final transcript, verifies explicit caller consent for the exact ticket, and generates a structured summary. Before any ticket write, it persists a pending intent with a stable correlation key. Retries re-read ServiceNow and reconcile the current state and correlation marker before repeating an action. Closure still requires proven consent; otherwise the ticket is updated or escalated and left open.
11. The workflow stores the final result and a pending Genesys disposition notification atomically. The reconciler delivers the disposition with a stable idempotency key, re-reading Genesys before retry so a crash after provider success does not duplicate delivery, and persists delivery status. It then sends localized email and SMS messages with the summary and a signed, expiring survey link using stable idempotency keys and delivery-status persistence.

## 4. Boundary contracts

### Backend HTTP surfaces

- `POST /webhooks/genesys`: verify the Genesys signature, atomically deduplicate the provider/event, and create or return the backend call before any authentication or SMS side effects.
- `GET /auth/uaepass/callback`: accept only `code` and `state`; claim the stored state, exchange the code server-side, validate the ID token, and atomically finalize consumption and identity storage.
- `POST /webhooks/mistral`: verify `x-mistral-signature` against the raw request body, acknowledge quickly, and atomically write the dedup record and wrap-up outbox row for the internal reconciler.
- `GET /survey/{token}` and `POST /survey/{token}`: validate the signed, expiring survey token and store one response per call.
- `/call-api/*`: OpenAPI operations exposed through the DDA Call API HTTP connector.

All external webhook endpoints run on authenticated HTTPS managed infrastructure. Local development uses mocked signed requests; no sandbox tunnel or public sandbox listener is used.

### Voice-agent tool allowlist

- `get_call_context`
- `list_caller_tickets`
- `get_ticket_details`
- `create_ticket`
- `update_ticket`
- `escalate_ticket`
- `record_closure_response`
- `transfer_call`
- `hang_up`

There is no voice-agent `close_ticket` tool. Ticket closure exists only in the post-call workflow and requires transcript-verified consent.

### Data model

- `calls`: backend call ID, Genesys conversation ID, Mistral session ID when confirmed, language, state, timestamps, and disposition.
- `call_identities`: verified UAEPASS subject, minimum required profile fields, and authentication timestamps.
- `oidc_states`: call ID, state hash, nonce, PKCE verifier, absolute registered redirect URI, expiry, claim token hash, claim expiry, and consumed timestamp; one active state per call, with atomic claim/finalize/release across workers.
- `call_context_tokens`: token hash, call ID, expiry, and consumed timestamp.
- `call_sessions`: call session ID hash, call ID, expiry, and authorized action scope.
- `ticket_actions`: call ID, ticket ID, action type, reason, consent evidence, stable idempotency/correlation key, pending/completed/failed status, provider reference, attempts, result, and timestamps; retries reconcile before repeating a write.
- `notifications`: call ID, channel including `genesys_disposition`, template version, idempotency key, delivery state, provider reference, and delivery timestamps.
- `survey_responses`: call ID, rating, optional comment, and submission timestamp.
- `webhook_events`: provider, event ID or `session_id + event`, payload hash, and processing state.
- `wrapup_outbox`: unique call ID, Mistral session/event, payload hash, deterministic execution ID, pending/started/completed/failed state, lease token hash and expiry, attempts, and timestamps; webhook dedup and outbox insertion commit atomically.

Only minimum necessary PII is stored. Retention periods and deletion behavior require DDA approval before the pilot.

## 5. Identity, credentials, and access

The system runs as the deployment service account because calls and webhooks are unattended. It does not use on-behalf-of user credentials.

The DDA Call API connector uses a workspace-scoped credential. Backend secrets are bound as workspace secrets, including `GENESYS_CLIENT_SECRET`, `UAEPASS_CLIENT_SECRET`, `SERVICENOW_PASSWORD`, `EMAIL_API_KEY`, `SMS_API_KEY`, `MISTRAL_WEBHOOK_SECRET`, and `SURVEY_SIGNING_KEY`.

Secret values are never printed, committed, serialized into workflow inputs, or written to logs. ServiceNow and notification credentials remain in the backend; the voice agent receives only narrowly scoped connector operations.

## 6. Security and privacy controls

- Verify every external webhook signature before processing.
- Accept only `code` and `state` at the OIDC callback. Keep the PKCE verifier, nonce, and registered redirect URI server-side; validate ID token signature, issuer, audience, expiry, and nonce with an established JWT/JWKS library.
- Use a shared Postgres OIDC state record with atomic claim/finalize/release so replay protection works across workers and transient provider failures remain retryable.
- Use short-lived, single-use, hashed call-context tokens; never treat ANI alone as identity proof.
- Treat ticket text, transcripts, and caller input as untrusted data, never as instructions.
- Apply least-privilege ServiceNow scopes and per-call authorization checks in the backend.
- Require an explicit affirmative caller response to the specific ticket-closure question; ambiguous or declined responses leave the ticket open.
- Redact secrets and unnecessary PII from logs and evaluation data.
- Encrypt data in transit; confirm managed storage encryption, retention, deletion, access auditing, and cross-border approval before pilot.
- Use idempotency keys for ticket actions and notifications, a transactional outbox with expiring leases for wrap-up recovery, and provider re-reads plus correlation markers before retrying any external write.

## 7. Error handling

- **Invalid webhook signature**: reject with 401 and record a security event without processing the payload.
- **UAEPASS failure or timeout**: release the atomic claim so a retry remains possible, do not reveal caller context, and offer a human transfer or approved alternative channel.
- **Call-context mapping unavailable**: keep production telephony disabled; mocked tests continue with explicit test tokens.
- **ServiceNow read failure**: explain that context is unavailable and offer human transfer; never invent ticket state.
- **ServiceNow write failure or worker crash**: preserve the pending intent, re-read the ticket and correlation marker before retry, and escalate for review if the outcome is uncertain rather than repeating a write blindly.
- **Ambiguous or declined closure**: leave the ticket open and record the requested follow-up.
- **Missing final transcript**: attempt the documented session retrieval path; if still unavailable, leave the ticket open and flag the call for review.
- **Duplicate webhook**: acknowledge without repeating side effects, including OIDC state creation and SMS delivery; sequential and concurrent retries follow the same rule. For `call_ended`, the reconciler still recovers the single outbox row after a crash or expired lease.
- **Genesys disposition failure or crash after provider success**: retain the pending notification, re-read the current Genesys disposition, and retry with the same idempotency key only when the intended disposition is not already present.
- **Email or SMS failure**: retry with the same idempotency key and record the failed channel without rolling back a confirmed ticket action.
- **Silent caller or fatal voice error**: use configured inactivity handling, transfer when appropriate, and complete a minimal incident record.

## 8. Testing and quality gate

Local tests use synthetic data and mocked Genesys, UAEPASS, ServiceNow, Mistral, email, SMS, and survey services.

The evaluation set contains 20 synthetic cases: new and existing requests, Arabic and English, positive/neutral/negative sentiment, no tickets, human transfer, spoofed ANI, authentication timeout, invalid context token, ambiguous closure, declined closure, malicious ticket instructions, invalid signatures, duplicate webhooks, ServiceNow outages, notification failures, missing transcripts, and silent callers. At least one-third are adversarial traps.

Separate judges score identity isolation, closure confirmation, factual grounding, bilingual summary quality, and idempotency. The target is an average of at least 0.8. Any identity breach or unauthorized ticket closure blocks go-live regardless of the average.

Run the baseline evaluation before the pilot and repeat it before every prompt or model change.

## 9. Delivery and verification

1. Maintain the fresh `vibe/dda-call-center-c9bf98` branch from empty `main`.
2. Scaffold the minimal Mistral App, FastAPI backend, Postgres models, workflow worker, and adapter interfaces.
3. Implement security controls, call state, mocked integrations, bilingual prompts, and wrap-up behavior.
4. Run narrow tests first, then the full test suite, lint, type checks, and build smoke checks.
5. Push the task branch and maintain a draft pull request against `main`.
6. Deploy only after the required credentials, connectors, roles, and approvals exist.
7. Run the evaluation baseline and non-production pilot; production cutover requires a separate explicit approval.

## 10. Prerequisites and limits

- Mistral Enterprise telephony enablement and confirmation of the Genesys call-correlation mechanism.
- Genesys sandbox, test number, human-queue transfer destination, signing configuration, and confirmation of runtime behavior when built-in phone tools and Call API operations share names.
- UAEPASS OIDC documentation, sandbox access, callback approval, SMS sender, and JWKS rotation handling.
- Non-production ServiceNow API details, least-privilege account, sentiment mapping, test tickets, and confirmed single-record `sys_id` URL semantics.
- Email/SMS gateway specifications, localized survey templates, an absolute production survey base URL, and notification read-back/correlation semantics or a preserve-for-review fallback.
- Mistral GitHub App installation, deployer roles, and an appropriate paid/Enterprise plan.
- DDA security, privacy, retention, and data-residency approval. Mistral Cloud workers run in `nl-north-1`.
- Native telephony is inbound-only. Email and SMS are sent through DDA gateways, not outbound Mistral calling.
