"""Signed Mistral intake and consent-safe durable wrap-up (plan task 9).

The HTTP boundary verifies the raw-body HMAC, atomically claims ``session_id + event`` and only
then enqueues durable work. Wrap-up uses exact transcript evidence for summaries, deterministic
consent evaluation, and Task 7's verified ownership/consent/state guards. Task 10 consumes the
returned `NotificationDispatch`; this module deliberately implements no notification template or
transport.
"""

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from db import get_session_maker
from dda_call_center.adapters.base import GatewayError, MistralGateway
from dda_call_center.adapters.mistral import (
    MistralConfigurationError,
    parse_transcript_turns,
    verify_mistral_signature,
)
from dda_call_center.models import (
    AcceptedWebhook,
    CallRecord,
    CallSummary,
    CallSummaryPrediction,
    ConsentEvidence,
    NotificationDispatch,
    TicketUpdate,
    TranscriptTurn,
    VerifiedIdentity,
    WebhookEventCreate,
    WrapupInput,
    WrapupResult,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.consent import evaluate_closure_consent
from dda_call_center.services.tickets import (
    ConsentRequired,
    TicketOwnershipError,
    TicketService,
    TicketStateError,
)
from env.dda_call_center import Settings
from sqlalchemy.ext.asyncio import AsyncSession

WRAPUP_WORKFLOW_NAME = "dda_call_wrapup"
_MISTRAL_PROVIDER = "mistral"
_CALL_ENDED = "call_ended"


class InvalidMistralSignature(ValueError):
    """The webhook HMAC is missing or invalid; the payload was not processed."""


class MalformedMistralWebhook(ValueError):
    """A correctly signed webhook does not have the documented envelope."""


class WrapupEnqueueError(RuntimeError):
    """Durable work could not be enqueued; the dedup claim was released for retry."""


class WrapupConfigurationError(RuntimeError):
    """No wrap-up runtime or external gateway transport has been configured."""


class WrapupCallNotFound(LookupError):
    """The backend call for a wrap-up request does not exist."""


class SummaryGroundingError(ValueError):
    """Structured output is not exactly grounded in the final transcript."""


class StructuredSummaryModel(Protocol):
    """Injectable structured-model boundary; it selects evidence, never prose or outcomes."""

    async def predict(
        self, call: CallRecord, transcript: list[TranscriptTurn]
    ) -> CallSummaryPrediction: ...


class WrapupRepository(Protocol):
    async def get(self, call_id: UUID) -> CallRecord | None: ...

    async def get_identity(self, call_id: UUID) -> VerifiedIdentity | None: ...

    async def get_wrapup_result(self, call_id: UUID) -> WrapupResult | None: ...

    async def complete_wrapup(
        self,
        call_id: UUID,
        result: WrapupResult,
        evidence: ConsentEvidence | None,
    ) -> WrapupResult: ...


class WebhookRepository(Protocol):
    async def get_by_mistral_session_id(self, session_id: str) -> CallRecord | None: ...

    async def record_webhook(self, event: WebhookEventCreate) -> bool: ...

    async def release_webhook(
        self, *, provider: str, session_id: str, event: str
    ) -> None: ...


@runtime_checkable
class WrapupEnqueuer(Protocol):
    async def enqueue(self, wrapup: WrapupInput) -> None: ...


class NotificationDispatcher(Protocol):
    """Task 10 boundary. Task 9 returns a dispatch DTO and never calls a transport."""

    async def dispatch(self, notification: NotificationDispatch) -> None: ...


class DurableWrapupEnqueuer:
    """Start one deterministic durable execution; duplicate IDs converge on the same work."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client

    async def enqueue(self, wrapup: WrapupInput) -> None:
        client = self._client
        if client is None:
            # Imported lazily so domain tests and the determinism sandbox import no API client.
            from mistralai_capabilities.workflows.client import get_client

            client = await get_client()
        await client.workflows.execute_workflow_async(
            workflow_identifier=WRAPUP_WORKFLOW_NAME,
            input=wrapup.model_dump(mode="json"),
            execution_id=f"dda-wrapup-{wrapup.call_id}",
        )


class ExtractiveSummaryModel:
    """Safe local default: select transcript quotes only and no ticket or outcome."""

    async def predict(
        self, call: CallRecord, transcript: list[TranscriptTurn]
    ) -> CallSummaryPrediction:
        del call
        evidence = [
            {"turn_index": index, "quote": turn.text[:4000]}
            for index, turn in enumerate(transcript[:12])
            if turn.speaker != "tool" and turn.text.strip()
        ]
        if not evidence:
            raise SummaryGroundingError("no transcript evidence is available")
        return CallSummaryPrediction.model_validate({"evidence": evidence})


def _contains_identifier(text: str, ticket_id: str) -> bool:
    return re.search(
        rf"(?<![\w]){re.escape(ticket_id)}(?![\w])",
        text,
        flags=re.IGNORECASE,
    ) is not None


async def summarize_call(
    call: CallRecord,
    transcript: list[TranscriptTurn],
    *,
    model: StructuredSummaryModel | None = None,
) -> CallSummary:
    """Build a summary exclusively from validated, exact transcript evidence.

    The structured model cannot supply summary prose, disposition, sentiment, or actions. Its
    ticket ID must occur in a selected exact quote. Any invented quote, index, or ticket number
    fails closed for review instead of reaching a ticket mutation.
    """

    if not transcript:
        raise SummaryGroundingError("no transcript evidence is available")
    predictor = model if model is not None else ExtractiveSummaryModel()
    prediction = await predictor.predict(call, transcript)
    if not isinstance(prediction, CallSummaryPrediction) or not prediction.evidence:
        raise SummaryGroundingError("structured summary evidence is invalid")

    lines: list[str] = []
    for evidence in prediction.evidence:
        if evidence.turn_index >= len(transcript):
            raise SummaryGroundingError("structured summary evidence index is invalid")
        turn = transcript[evidence.turn_index]
        if not evidence.quote.strip() or evidence.quote not in turn.text:
            raise SummaryGroundingError("structured summary quote is not in the transcript")
        lines.append(f"{turn.speaker}: {evidence.quote}")

    ticket_id = prediction.ticket_id
    if ticket_id is not None and not any(
        _contains_identifier(evidence.quote, ticket_id)
        for evidence in prediction.evidence
    ):
        raise SummaryGroundingError("structured summary ticket is not in the evidence")
    return CallSummary(
        language=call.language,
        summary="\n".join(lines),
        disposition="completed",
        ticket_id=ticket_id,
        sentiment=None,
    )


class WrapupService:
    """Apply one permitted post-call outcome and persist its final disposition."""

    def __init__(
        self,
        repository: WrapupRepository,
        mistral: MistralGateway,
        tickets: TicketService,
        summary_model: StructuredSummaryModel | None = None,
    ) -> None:
        self._repository = repository
        self._mistral = mistral
        self._tickets = tickets
        self._summary_model = summary_model

    async def run(
        self, call_id: UUID, transcript: list[TranscriptTurn] | None = None
    ) -> WrapupResult:
        existing = await self._repository.get_wrapup_result(call_id)
        if existing is not None:
            return existing
        call = await self._repository.get(call_id)
        if call is None:
            raise WrapupCallNotFound("call not found")

        final_transcript = transcript
        if not final_transcript:
            final_transcript = await self._retrieve_transcript(call)
        if not final_transcript:
            return await self._review(
                call_id,
                reason="Final transcript is unavailable",
            )

        try:
            summary = await summarize_call(
                call, final_transcript, model=self._summary_model
            )
        except SummaryGroundingError:
            return await self._review(
                call_id,
                reason="Summary evidence is not grounded in the transcript",
            )

        ticket_id = summary.ticket_id
        if ticket_id is None:
            final_summary = summary.model_copy(update={"disposition": "completed"})
            return await self._persist(
                self._result(call_id, "completed", summary=final_summary), None
            )

        identity = await self._repository.get_identity(call_id)
        if identity is None:
            return await self._review(
                call_id,
                ticket_id=ticket_id,
                summary=summary,
                reason="Verified call identity is unavailable",
            )
        evidence = evaluate_closure_consent(final_transcript, ticket_id)
        if evidence is not None:
            return await self._close(call_id, ticket_id, evidence, summary, identity)
        return await self._leave_open(call_id, ticket_id, summary, identity)

    async def _retrieve_transcript(self, call: CallRecord) -> list[TranscriptTurn]:
        if call.mistral_session_id is None:
            return []
        try:
            return await self._mistral.get_transcript(call.mistral_session_id)
        except GatewayError:
            # Retrieval is best effort. After the gateway's own retry policy, review is safer
            # than inventing a summary or closing a ticket without the final transcript.
            return []

    async def _close(
        self,
        call_id: UUID,
        ticket_id: str,
        evidence: ConsentEvidence,
        summary: CallSummary,
        identity: VerifiedIdentity,
    ) -> WrapupResult:
        closure_summary = summary.model_copy(update={"disposition": "closed"})
        try:
            await self._tickets.close_with_consent(
                ticket_id,
                evidence,
                closure_summary,
                identity=identity,
            )
        except TicketOwnershipError:
            return await self._review(
                call_id,
                ticket_id=ticket_id,
                summary=summary,
                evidence=evidence,
                reason="Ticket ownership could not be verified",
            )
        except ConsentRequired:
            return await self._leave_open(call_id, ticket_id, summary, identity)
        except TicketStateError:
            reason = "Ticket state changed before closure; human review is required"
            try:
                await self._tickets.escalate_with_identity(
                    ticket_id, reason, identity=identity
                )
            except TicketOwnershipError:
                pass
            return await self._review(
                call_id,
                ticket_id=ticket_id,
                summary=summary,
                evidence=evidence,
                ticket_action="escalate",
                reason=reason,
            )
        return await self._persist(
            self._result(
                call_id,
                "closed",
                ticket_action="close",
                ticket_id=ticket_id,
                summary=closure_summary,
                evidence=evidence,
            ),
            evidence,
        )

    async def _leave_open(
        self,
        call_id: UUID,
        ticket_id: str,
        summary: CallSummary,
        identity: VerifiedIdentity,
    ) -> WrapupResult:
        final_summary = summary.model_copy(
            update={"disposition": "follow_up_required"}
        )
        notes = (
            "Caller consent to closure was not proven; ticket left open.\n"
            f"{summary.summary}"
        )
        try:
            await self._tickets.update_with_identity(
                ticket_id,
                TicketUpdate(work_notes=notes),
                identity=identity,
            )
        except TicketOwnershipError:
            return await self._review(
                call_id,
                ticket_id=ticket_id,
                summary=summary,
                reason="Ticket ownership could not be verified",
            )
        return await self._persist(
            self._result(
                call_id,
                "follow_up_required",
                ticket_action="update",
                ticket_id=ticket_id,
                summary=final_summary,
                reason="Closure consent was not proven",
            ),
            None,
        )

    async def _review(
        self,
        call_id: UUID,
        *,
        ticket_id: str | None = None,
        summary: CallSummary | None = None,
        evidence: ConsentEvidence | None = None,
        ticket_action: str = "review",
        reason: str,
    ) -> WrapupResult:
        review_summary = (
            summary.model_copy(update={"disposition": "review_required"})
            if summary is not None
            else None
        )
        return await self._persist(
            self._result(
                call_id,
                "review_required",
                ticket_action=ticket_action,
                ticket_id=ticket_id,
                review_required=True,
                summary=review_summary,
                evidence=evidence,
                reason=reason,
                notify=False,
            ),
            evidence,
        )

    def _result(
        self,
        call_id: UUID,
        disposition: str,
        *,
        ticket_action: str | None = None,
        ticket_id: str | None = None,
        review_required: bool = False,
        summary: CallSummary | None = None,
        evidence: ConsentEvidence | None = None,
        reason: str | None = None,
        notify: bool = True,
    ) -> WrapupResult:
        dispatch = (
            NotificationDispatch(
                call_id=call_id,
                summary=summary,
                disposition=disposition,
            )
            if notify and not review_required and summary is not None
            else None
        )
        return WrapupResult(
            call_id=call_id,
            disposition=disposition,
            ticket_action=ticket_action,
            ticket_id=ticket_id,
            review_required=review_required,
            summary=summary,
            consent_evidence=evidence,
            notification_dispatch=dispatch,
            reason=reason,
        )

    async def _persist(
        self, result: WrapupResult, evidence: ConsentEvidence | None
    ) -> WrapupResult:
        return await self._repository.complete_wrapup(
            result.call_id, result, evidence
        )


_default_service_factory: Callable[[], WrapupService] | None = None


def configure_wrapup_service(
    factory: Callable[[], WrapupService] | None,
) -> None:
    """Configure the worker's production runtime; tests can instead pass `service` directly."""

    global _default_service_factory
    _default_service_factory = factory


async def run_wrapup(
    call_id: UUID,
    *,
    service: WrapupService | None = None,
    transcript: list[TranscriptTurn] | None = None,
) -> WrapupResult:
    """Run wrap-up through the configured runtime or an explicitly injected service."""

    selected = service
    if selected is None and _default_service_factory is not None:
        selected = _default_service_factory()
    if selected is None:
        raise WrapupConfigurationError("wrap-up runtime is not configured")
    return await selected.run(call_id, transcript)


@dataclass(frozen=True)
class _WebhookPayload:
    event: str
    session_id: str
    transcript: list[TranscriptTurn] | None


def _parse_webhook(raw_body: bytes) -> _WebhookPayload:
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MalformedMistralWebhook("malformed Mistral webhook") from None
    if not isinstance(payload, Mapping):
        raise MalformedMistralWebhook("malformed Mistral webhook")
    event = payload.get("event")
    data = payload.get("data")
    if not isinstance(event, str) or not event or not isinstance(data, Mapping):
        raise MalformedMistralWebhook("malformed Mistral webhook")
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise MalformedMistralWebhook("malformed Mistral webhook")
    raw_transcript = data.get("transcript")
    try:
        transcript = (
            None
            if raw_transcript is None
            else parse_transcript_turns(raw_transcript)
        )
    except (TypeError, ValueError):
        raise MalformedMistralWebhook("malformed Mistral transcript") from None
    return _WebhookPayload(event, session_id, transcript)


async def _record_rejected_signature(
    repository: WebhookRepository, raw_body: bytes
) -> None:
    digest = hashlib.sha256(raw_body).hexdigest()
    try:
        await repository.record_webhook(
            WebhookEventCreate(
                provider=_MISTRAL_PROVIDER,
                event="invalid_signature",
                event_id=f"sha256:{digest}",
                payload_hash=digest,
                processing_state="rejected",
            )
        )
    except Exception:
        # The 401 is authoritative even if the best-effort security event cannot be stored.
        pass


async def _handle_valid_webhook(
    payload: _WebhookPayload,
    raw_body: bytes,
    repository: WebhookRepository,
    enqueuer: WrapupEnqueuer,
) -> AcceptedWebhook:
    if payload.event != _CALL_ENDED:
        return AcceptedWebhook(disposition="ignored")
    call = await repository.get_by_mistral_session_id(payload.session_id)
    first_delivery = await repository.record_webhook(
        WebhookEventCreate(
            provider=_MISTRAL_PROVIDER,
            event=payload.event,
            session_id=payload.session_id,
            payload_hash=hashlib.sha256(raw_body).hexdigest(),
            processing_state="received" if call is not None else "review_required",
        )
    )
    if not first_delivery:
        return AcceptedWebhook(
            duplicate=True,
            call_id=call.id if call is not None else None,
            disposition=(
                (call.disposition or "pending")
                if call is not None
                else "review_required"
            ),
        )
    if call is None:
        return AcceptedWebhook(disposition="review_required")
    try:
        await enqueuer.enqueue(
            WrapupInput(call_id=call.id, transcript=payload.transcript)
        )
    except Exception:
        try:
            await repository.release_webhook(
                provider=_MISTRAL_PROVIDER,
                session_id=payload.session_id,
                event=payload.event,
            )
        except Exception:
            pass
        raise WrapupEnqueueError("durable wrap-up could not be enqueued") from None
    return AcceptedWebhook(call_id=call.id, disposition="pending")


async def handle_mistral_webhook(
    raw_body: bytes,
    signature: str,
    *,
    settings: Settings | None = None,
    session: AsyncSession | None = None,
    repository: WebhookRepository | None = None,
    enqueuer: WrapupEnqueuer | None = None,
) -> AcceptedWebhook:
    """Verify, deduplicate, and enqueue; never execute wrap-up in the HTTP request."""

    selected_settings = settings if settings is not None else Settings.from_env()
    secret = selected_settings.mistral_webhook_secret
    if secret is None:
        raise MistralConfigurationError("Mistral webhook intake is not configured")
    verified = verify_mistral_signature(
        raw_body, secret.get_secret_value(), signature
    )

    if not verified:
        if repository is not None:
            await _record_rejected_signature(repository, raw_body)
        elif session is not None:
            await _record_rejected_signature(CallRepository(session), raw_body)
        else:
            try:
                async with get_session_maker()() as owned:
                    await _record_rejected_signature(CallRepository(owned), raw_body)
            except Exception:
                pass
        raise InvalidMistralSignature("invalid Mistral webhook signature")

    # Parsing and all side effects happen only after raw-body verification.
    payload = _parse_webhook(raw_body)
    selected_enqueuer = enqueuer if enqueuer is not None else DurableWrapupEnqueuer()
    if repository is not None:
        return await _handle_valid_webhook(
            payload, raw_body, repository, selected_enqueuer
        )
    if session is not None:
        return await _handle_valid_webhook(
            payload, raw_body, CallRepository(session), selected_enqueuer
        )
    async with get_session_maker()() as owned:
        return await _handle_valid_webhook(
            payload, raw_body, CallRepository(owned), selected_enqueuer
        )
