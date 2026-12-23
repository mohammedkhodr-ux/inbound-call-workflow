# Genesys Cloud architect flow: DDA inbound call pilot (plan task 11)

This document is the Genesys-side contract for the DDA call-center pilot. It describes what
Genesys Cloud must deliver, what the DDA call app expects, and which runtime behaviors must be
confirmed in the Genesys sandbox before the integration pilot. Nothing here has been executed
against a real Genesys organization; every value named below is a prerequisite to supply, not a
configured fact (see `docs/deployment.md`).

## Call flow

1. **Inbound call.** A citizen calls the DDA test number. Genesys owns the number, the IVR, and
   the language selection (Arabic or English).
2. **Signed call event.** Genesys delivers a signed `call_inbound` event to
   `POST /webhooks/genesys` containing `conversation_id`, `ani`, and `language`.
   - The app verifies the raw-body HMAC (`x-genesys-signature: sha256=<hex>`) before any
     processing; invalid signatures answer 401 and record a value-free security event.
   - The provider/event dedup record commits **before** any authentication or SMS side effect,
     so sequential and concurrent retries of the same event are acknowledged without repeating
     them.
   - The ANI only addresses the authentication SMS; it never proves identity.
3. **Audio forwarding.** Genesys forwards the call audio to the Mistral SIP endpoint (native
   Voice Agent telephony, inbound-only, Enterprise plan required).
4. **Authentication.** The app sends a single-use HTTPS UAEPASS sign-in link by SMS. The caller
   approves in UAEPASS; the callback (`GET /auth/uaepass/callback`) accepts only `code` and
   `state`.
5. **Voice session.** The Mistral voice agent exchanges a short-lived, single-use
   `call_context_token` through `get_call_context` and receives only the minimum authorized
   caller context. Every later Call API operation requires the returned `call_session_id`.
   - **Prerequisite:** Mistral must confirm the Genesys-to-Mistral call-correlation mapping
     that associates the Genesys conversation with the voice session. Production telephony
     remains disabled until that confirmation exists.
6. **Conversation.** The agent greets in the selected language, acknowledges relevant open
   tickets, and uses only the allowlisted server-side tools: `get_call_context`,
   `list_caller_tickets`, `get_ticket_details`, `create_ticket`, `update_ticket`,
   `escalate_ticket`, `record_closure_response`, `transfer_call`, `hang_up`. There is **no**
   `close_ticket` tool; ticket closure exists only in the post-call workflow and requires
   transcript-verified consent for the exact ticket.
7. **Transfer.** `transfer_call` hands the call to the configured human queue. **Prerequisite:**
   the real human-queue transfer destination must be supplied and confirmed in the sandbox.
8. **Call end.** Mistral delivers a signed `call_ended` webhook
   (`POST /webhooks/mistral`, `x-mistral-signature: hmac-sha256=<hex>`). The app verifies the
   raw-body HMAC, deduplicates `session_id + event`, and writes the wrap-up outbox row
   atomically; an internal reconciler (no public listener) runs the durable wrap-up.
9. **Disposition.** The reconciler delivers the final disposition back to Genesys with a stable
   idempotency/correlation key, re-reading the current Genesys disposition before any retry so
   a crash after provider success never duplicates delivery.
10. **Follow-up.** The caller receives a localized email and SMS with the call summary and a
    signed, expiring survey link (`SURVEY_BASE_URL` + `/survey/{token}`).

## Genesys prerequisites to confirm in the sandbox

- **Sandbox and test number** with signed call-event delivery configured (the HMAC secret is
  bound as the `GENESYS_CLIENT_SECRET` workspace secret).
- **Signing configuration**: the exact header name, prefix, and algorithm Genesys sends, matched
  against the app's verification (`sha256=<hex>` over the raw body).
- **Real human-queue transfer destination** for `transfer_call`.
- **Built-in phone-tool versus Call API name-collision runtime check**: phone calls support
  server-side tools only. When a built-in phone tool and a Call API operation share a name
  (for example `transfer_call`), confirm in the sandbox which implementation the runtime
  invokes and how collisions are resolved, before the pilot.
- **Correlation-key read-back**: confirm that Genesys exposes the stored disposition and its
  correlation key on read (`get_disposition`), so the reconciler can prove prior delivery
  before retrying. Without read-back, delivery intents are preserved for review rather than
  blindly resent.
- **SIP forwarding target** for the audio leg, once Mistral confirms the correlation mechanism.

## Boundary contracts the app enforces (for the Genesys architect)

- All webhooks arrive on authenticated HTTPS managed infrastructure; local development uses
  mocked signed requests — no sandbox tunnel or public sandbox listener is used.
- Duplicate event delivery is safe by construction: dedup commits before side effects.
- Disposition delivery is idempotent by construction: stable key plus provider re-read before
  retry; uncertain states go to review instead of repeating a write.
- The voice agent holds no ServiceNow, UAEPASS, email, or SMS credentials; it reaches only the
  allowlisted Call API operations through the DDA Call API HTTP connector.
