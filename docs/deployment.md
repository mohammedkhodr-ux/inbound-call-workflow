# DDA call-center pilot: deployment runbook (plan task 11)

This runbook lists every external prerequisite for the non-production integration pilot and the
verification scope that is already proven locally. **Nothing here has been executed against a
real provider**: real provider transports, provider read-back, and the full deployment
composition remain external prerequisites until they are supplied and approved. Production
cutover requires a separate explicit approval (spec sections 1, 9, 10).

## What is proven locally (this repository)

- The full call flow runs against disposable loopback Postgres with injectable in-memory mocks
  for Genesys, UAEPASS, ServiceNow, Mistral transcript retrieval, email, and SMS — no real
  network calls (`apps/api/tests/test_call_flow.py`, `make eval`).
- The 20-case synthetic evaluation passes the go-live gate (average >= 0.8, zero blockers):
  identity isolation, consent-safe closure, factual grounding, bilingual summary quality, and
  idempotency (`evals/rubrics.md`).
- `make verify` runs the full unfiltered pytest suite, Ruff, mypy, whole-app OpenAPI validation
  (`gen-openapi --check`), and the scaffold checks. The Docker image build smoke is **NOT RUN**
  in this unprivileged sandbox (`dockerd` cannot start as uid 999 and no rootless tooling is
  available); it remains required before any real deployment.

## External pilot prerequisites

Every item below must be supplied and confirmed before the integration pilot. None of them is
implemented or mocked away in this repository.

### Mistral platform

1. **Enterprise telephony enablement, inbound-only.** Native Mistral Voice Agent telephony over
   SIP must be enabled on an appropriate paid/Enterprise plan. Native telephony is inbound-only;
   email and SMS go through DDA gateways, not outbound Mistral calling.
2. **Genesys call-correlation confirmation.** Mistral must confirm the per-call context
   mechanism that associates a Genesys conversation with the Mistral voice session (the
   short-lived, single-use `call_context_token` flow). Production telephony stays disabled
   until this confirmation exists; tests inject the token directly.
3. **Mistral GitHub App installation, deployer roles, and plan.** The GitHub App must be
   installed on this repository, the deployer roles granted, and the workspace plan confirmed
   as appropriate paid/Enterprise before `mistral deploy`.
4. **Data residency.** Mistral Cloud workers run in `nl-north-1`; DDA must approve that region
   for this data.

### Genesys Cloud

5. **Sandbox, test number, and signing configuration.** A Genesys sandbox with an inbound test
   number, the signed call-event delivery configuration (the `x-genesys-signature` raw-body
   HMAC secret), and the SIP forwarding target.
6. **Real human-queue transfer destination.** The queue/flow URI that `transfer_call` targets
   in the pilot; the local mocks record the intent only.
7. **Built-in phone-tool versus Call API name-collision runtime check.** Phone calls support
   server-side tools only. When a built-in phone tool (for example `transfer_call`) and a Call
   API operation share a name, the runtime behavior must be confirmed in the sandbox before the
   pilot; the backend allowlist deliberately has no `close_ticket` operation.
8. **Correlation-key read-back.** Genesys must confirm read-back of the disposition
   correlation key (`GenesysGateway.get_disposition`) so the reconciler can prove prior
   delivery before any retry; without it, delivery intents are preserved for review rather
   than blindly resent.

### UAEPASS

9. **Sandbox access and OIDC documentation**, including the registered, absolute callback URL
   (`OIDC_REDIRECT_URI`; relative values are rejected and unset values block the flow).
10. **Callback approval and SMS sender** for the single-use authentication link.
11. **JWKS rotation handling**: the ID-token validation must follow UAEPASS key rotation
    (`UAEPASS_JWKS_ENDPOINT`); rotation behavior is verified against the sandbox, not assumed.

### ServiceNow

12. **Non-production instance and least-privilege account** (`SERVICENOW_INSTANCE_URL`,
    `SERVICENOW_USERNAME`, `SERVICENOW_PASSWORD` as a workspace secret).
13. **Sentiment mapping**: the existing sentiment field name (`SERVICENOW_SENTIMENT_FIELD`) or
    confirmation that fallback classification applies. Sentiment adjusts empathy and tone only.
14. **Test tickets** owned by synthetic pilot subjects.
15. **Confirmed single-record `sys_id` URL semantics**: the adapter must confirm how the
    instance addresses a single record by `sys_id` in URLs before any write is attempted
    against it.

### Notifications and survey

16. **Email/SMS gateway specifications** (DDA gateways; `EMAIL_API_KEY`, `SMS_API_KEY` as
    workspace secrets) including **delivery read-back/correlation semantics**. Where a channel
    cannot prove prior delivery, the service preserves the intent for review instead of
    resending (the preserve-for-review fallback) — the pilot must confirm which behavior each
    gateway supports.
17. **Absolute production `SURVEY_BASE_URL`** (https, with host). Unset or relative values fail
    notification wiring closed rather than emitting a broken link.
18. **Localized survey and notification templates** (Arabic and English) approved by DDA.

### Approvals

19. **DDA security, privacy, retention, and data-residency approval**, including retention
    periods and deletion behavior for calls, identities, transcripts, ticket actions,
    notifications, and survey responses (spec section 4: only minimum necessary PII is stored,
    and retention requires DDA approval before the pilot).
20. **Secrets as workspace secrets**: `GENESYS_CLIENT_SECRET`, `UAEPASS_CLIENT_SECRET`,
    `SERVICENOW_PASSWORD`, `EMAIL_API_KEY`, `SMS_API_KEY`, `MISTRAL_WEBHOOK_SECRET`,
    `SURVEY_SIGNING_KEY`. Values are never printed, committed, serialized into workflow inputs,
    or written to logs.

## Pilot execution order

1. Supply and confirm every prerequisite above; record the confirmations in the pilot ticket.
2. Run the baseline evaluation (`make eval`) and `make verify` on the exact commit to deploy.
3. Deploy with `mistral deploy` only after the GitHub App, deployer roles, and plan are in
   place; push the commit first.
4. Run the non-production pilot on the Genesys test number against the non-production
   ServiceNow instance.
5. Re-run the baseline evaluation before every prompt or model change.
6. Production cutover requires a separate explicit approval; it is out of scope here.
