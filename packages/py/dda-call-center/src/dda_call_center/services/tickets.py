"""Guarded ticket context and actions (plan task 7).

`TicketService` sits between the call-session authorization of Task 6 and the `ServiceNowGateway`
of Task 4. Every read scopes the gateway query to the backend-verified identity subject; every
mutation re-authorizes the call session (scope and expiry checked here, current Postgres state
revalidated by the authorizer) and checks ticket ownership through the verified-subject list
before any write. Caller-supplied identity is never accepted: `create` rejects a
`TicketCreate.caller_subject` that is not the verified subject, and `update` refuses state changes
so a ticket can never be closed through the update path.

`close_with_consent` is the only closure path. It requires ConsentEvidence for the exact ticket,
a summary for the same ticket, and an explicit caller affirmation — a conservative exact-match
allowlist in English and Arabic, so ambiguous, declined, silent, or injected answers all fail.
It then validates the ticket's current state through the gateway's guarded close; missing
evidence, ambiguity, decline, a different ticket, stale state, or missing ownership all leave the
ticket open and raise a value-free error carrying no ticket or caller data.

All ticket and summary text is treated as untrusted data, never as instructions.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import NoReturn, Protocol
from uuid import UUID

from dda_call_center.adapters.base import GatewayStateError, ServiceNowGateway
from dda_call_center.models import (
    CallSession,
    CallSummary,
    ConsentEvidence,
    DTO,
    Ticket,
    TicketCreate,
    TicketIntent,
    TicketUpdate,
    VerifiedIdentity,
)
from dda_call_center.services.context import CallAction, CallContextService
from dda_call_center.services.sentiment import SentimentService
from pydantic import Field


class TicketContext(DTO):
    """The caller's tickets plus the tone-only sentiment label for the call context."""

    tickets: list[Ticket]
    sentiment: str | None = Field(default=None, min_length=1)


class TicketServiceError(RuntimeError):
    """Base class for value-free ticket service failures."""


class TicketActionNotAllowedError(TicketServiceError):
    """The call session does not allow the action, or the action is forbidden outright."""


class TicketSessionExpiredError(TicketServiceError):
    """The call session is expired or carries an invalid expiry."""


class TicketOwnershipError(TicketServiceError):
    """The ticket is outside the verified subject's scope, or the identity does not match."""


class TicketStateError(TicketServiceError):
    """The ticket's state changed before the guarded write; the ticket is left open."""


class ConsentRequired(TicketServiceError):
    """Closure consent is missing, ambiguous, declined, or for a different ticket."""


class TicketIntentConfigurationError(TicketServiceError):
    """An idempotent write was requested without its persistence/call context."""


class TicketIntentRepository(Protocol):
    async def get_ticket_intent(self, idempotency_key: str) -> TicketIntent | None: ...

    async def save_ticket_intent(self, intent: TicketIntent) -> TicketIntent: ...

    async def record_ticket_intent_attempt(
        self, idempotency_key: str
    ) -> TicketIntent: ...

    async def complete_ticket_intent(
        self,
        idempotency_key: str,
        ticket: Ticket,
        *,
        provider_reference: str | None = None,
    ) -> TicketIntent: ...

    async def fail_ticket_intent(
        self, idempotency_key: str, reason: str
    ) -> TicketIntent: ...


def correlation_marker(idempotency_key: str) -> str:
    """Stable marker embedded in existing ServiceNow notes/reason fields."""

    return f"[dda-wrapup:{idempotency_key}]"


def _marked_notes(idempotency_key: str, text: str, baseline: str | None) -> str:
    suffix = f"\n{baseline}" if baseline else ""
    return f"{correlation_marker(idempotency_key)}\n{text}{suffix}"


def _has_marker(text: str | None, idempotency_key: str) -> bool:
    return text is not None and correlation_marker(idempotency_key) in text


_CLOSED_STATES = frozenset({"closed", "resolved", "completed", "complete"})
_UNCERTAIN_REASON = "ticket state is uncertain; review required"


class SessionAuthorizer(Protocol):
    """Resolves the backend-verified identity for a call session and action.

    The production implementation revalidates the session against current Postgres state; tests
    use a fake. TicketService never accepts identity from the caller.
    """

    async def authorize(
        self, session: CallSession, action: CallAction
    ) -> VerifiedIdentity: ...


class ContextSessionAuthorizer:
    """Production `SessionAuthorizer` over the Task 6 call-context service."""

    def __init__(self, context: CallContextService) -> None:
        self._context = context

    async def authorize(
        self, session: CallSession, action: CallAction
    ) -> VerifiedIdentity:
        authorized = await self._context.require_authorized_call(
            session.session_id, action
        )
        return authorized.identity


# Conservative exact-match allowlist of explicit affirmations, in normalized form (see
# `_normalize_answer`). Anything outside this list — ambiguous, declined, silent, or injected
# text — is not consent, so closure never happens on a maybe.
_AFFIRMATIVE_ANSWERS = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yes please",
        "yeah please",
        "go ahead",
        "please go ahead",
        "correct",
        "confirm",
        "confirmed",
        "please confirm",
        "please close",
        "please close it",
        "please close the ticket",
        "close it",
        "close the ticket",
        "resolved",
        "it is resolved",
        "that is resolved",
        "that is right",
        "thats right",
        "absolutely",
        "definitely",
        "نعم",
        "نعم من فضلك",
        "صحيح",
        "مؤكد",
        "اغلق التذكرة",
        "نعم اغلق التذكرة",
    }
)


def _normalize_answer(answer: str) -> str:
    """Lowercase, drop apostrophes, replace other punctuation with spaces, collapse whitespace."""

    cleaned: list[str] = []
    for char in answer.strip().lower():
        if char in {"'", "’"}:
            continue
        cleaned.append(char if char.isalnum() else " ")
    return " ".join("".join(cleaned).split())


def is_explicit_affirmation(answer: str) -> bool:
    """Return True only for a conservative exact-match explicit affirmation."""

    return _normalize_answer(answer) in _AFFIRMATIVE_ANSWERS


class TicketService:
    """Verified-subject ticket context and guarded ticket actions."""

    def __init__(
        self,
        servicenow: ServiceNowGateway,
        authorizer: SessionAuthorizer,
        sentiment: SentimentService | None = None,
        *,
        intent_repository: TicketIntentRepository | None = None,
        call_id: UUID | None = None,
        max_attempts: int = 3,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("invalid ticket attempt configuration")
        self._servicenow = servicenow
        self._authorizer = authorizer
        self._sentiment = sentiment if sentiment is not None else SentimentService()
        self._intent_repository = intent_repository
        self._call_id = call_id
        self._max_attempts = max_attempts

    def for_call(self, call_id: UUID) -> "TicketService":
        """Bind the same guards and intent store to one post-call wrap-up."""

        return TicketService(
            self._servicenow,
            self._authorizer,
            self._sentiment,
            intent_repository=self._intent_repository,
            call_id=call_id,
            max_attempts=self._max_attempts,
        )

    async def list_context(self, identity: VerifiedIdentity) -> TicketContext:
        """List tickets scoped to the verified subject, with the tone-only sentiment label."""

        tickets = await self._servicenow.list_tickets(identity.subject)
        sentiment = await self._sentiment.sentiment_for(tickets)
        return TicketContext(tickets=tickets, sentiment=sentiment)

    async def create(self, request: TicketCreate, session: CallSession) -> Ticket:
        identity = await self._authorize(session, CallAction.CREATE_TICKET)
        if request.caller_subject != identity.subject:
            raise TicketOwnershipError("ticket caller is not the verified identity")
        return await self._servicenow.create_ticket(request)

    async def update(
        self,
        ticket_id: str,
        request: TicketUpdate,
        session: CallSession,
        *,
        idempotency_key: str | None = None,
    ) -> Ticket:
        identity = await self._authorize(session, CallAction.UPDATE_TICKET)
        if request.state is not None:
            # Closure exists only in close_with_consent; update can never change state.
            raise TicketActionNotAllowedError(
                "ticket state changes are not allowed through update"
            )
        await self._require_ownership(identity, ticket_id)
        if idempotency_key is None:
            return await self._servicenow.update_ticket(ticket_id, request)
        return await self._update_intent(
            session.call_id,
            ticket_id,
            request,
            identity,
            idempotency_key,
        )

    async def escalate(
        self,
        ticket_id: str,
        reason: str,
        session: CallSession,
        *,
        idempotency_key: str | None = None,
    ) -> Ticket:
        identity = await self._authorize(session, CallAction.ESCALATE_TICKET)
        await self._require_ownership(identity, ticket_id)
        if idempotency_key is None:
            return await self._servicenow.escalate_ticket(ticket_id, reason)
        return await self._escalate_intent(
            session.call_id,
            ticket_id,
            reason,
            identity,
            idempotency_key,
        )

    async def update_with_identity(
        self,
        ticket_id: str,
        request: TicketUpdate,
        *,
        identity: VerifiedIdentity,
        idempotency_key: str | None = None,
        call_id: UUID | None = None,
    ) -> Ticket:
        """Post-call update with verified ownership and optional crash recovery."""

        if request.state is not None:
            raise TicketActionNotAllowedError(
                "ticket state changes are not allowed through update"
            )
        await self._require_ownership(identity, ticket_id)
        if idempotency_key is None:
            return await self._servicenow.update_ticket(ticket_id, request)
        return await self._update_intent(
            self._resolve_call_id(call_id),
            ticket_id,
            request,
            identity,
            idempotency_key,
        )

    async def escalate_with_identity(
        self,
        ticket_id: str,
        reason: str,
        *,
        identity: VerifiedIdentity,
        idempotency_key: str | None = None,
        call_id: UUID | None = None,
    ) -> Ticket:
        """Post-call escalation with verified ownership and optional crash recovery."""

        await self._require_ownership(identity, ticket_id)
        if idempotency_key is None:
            return await self._servicenow.escalate_ticket(ticket_id, reason)
        return await self._escalate_intent(
            self._resolve_call_id(call_id),
            ticket_id,
            reason,
            identity,
            idempotency_key,
        )

    async def close_with_consent(
        self,
        ticket_id: str,
        evidence: ConsentEvidence | None,
        summary: CallSummary,
        *,
        identity: VerifiedIdentity,
        idempotency_key: str | None = None,
        call_id: UUID | None = None,
    ) -> Ticket:
        """Close the exact ticket only on proven, explicit, matching caller consent.

        Every failure — missing evidence, evidence or summary for a different ticket, an
        ambiguous/declined/injected answer, missing ownership, or a stale state — raises a
        value-free error and leaves the ticket open. The verified `identity` is the backend's
        wrap-up identity for the call; it is never accepted from the caller.
        """

        if evidence is None:
            raise ConsentRequired("closure consent evidence is missing")
        if evidence.ticket_id != ticket_id:
            raise ConsentRequired("closure consent does not match the ticket")
        if summary.ticket_id is not None and summary.ticket_id != ticket_id:
            raise ConsentRequired("call summary does not match the ticket")
        if not is_explicit_affirmation(evidence.answer):
            raise ConsentRequired("closure consent is not an explicit affirmation")
        await self._require_ownership(identity, ticket_id)
        if idempotency_key is not None:
            return await self._close_intent(
                self._resolve_call_id(call_id),
                ticket_id,
                evidence,
                summary,
                identity,
                idempotency_key,
            )
        current = await self._servicenow.get_ticket(ticket_id)
        try:
            return await self._servicenow.close_ticket(
                ticket_id, summary.summary, expected_state=current.state
            )
        except GatewayStateError:
            raise TicketStateError("ticket state changed before closure") from None

    def _resolve_call_id(self, call_id: UUID | None) -> UUID:
        selected = call_id or self._call_id
        if selected is None:
            raise TicketIntentConfigurationError(
                "idempotent ticket writes require a call context"
            )
        return selected

    def _intents(self) -> TicketIntentRepository:
        if self._intent_repository is None:
            raise TicketIntentConfigurationError(
                "idempotent ticket writes require an intent repository"
            )
        return self._intent_repository

    async def _prepare_intent(
        self,
        *,
        call_id: UUID,
        ticket_id: str,
        action: str,
        idempotency_key: str,
        current: Ticket,
        reason: str | None,
        evidence: ConsentEvidence | None,
    ) -> TicketIntent:
        repository = self._intents()
        intent = await repository.get_ticket_intent(idempotency_key)
        if intent is None:
            intent = await repository.save_ticket_intent(
                TicketIntent(
                    idempotency_key=idempotency_key,
                    call_id=call_id,
                    ticket_id=ticket_id,
                    action_type=action,
                    expected_state=current.state,
                    expected_work_notes=current.work_notes,
                    reason=reason,
                    consent_evidence=evidence,
                )
            )
        if (
            intent.call_id != call_id
            or intent.ticket_id != ticket_id
            or intent.action_type != action
        ):
            raise TicketStateError("ticket intent key is already bound")
        if intent.status == "failed":
            raise TicketStateError(_UNCERTAIN_REASON)
        return intent

    async def _uncertain(self, intent: TicketIntent) -> NoReturn:
        await self._intents().fail_ticket_intent(
            intent.idempotency_key, _UNCERTAIN_REASON
        )
        raise TicketStateError(_UNCERTAIN_REASON)

    async def _already_applied(
        self, intent: TicketIntent, current: Ticket
    ) -> bool:
        """Re-read state/notes/marker; uncertainty never permits another write."""

        key = intent.idempotency_key
        marked = _has_marker(current.work_notes, key)
        state = current.state.casefold()
        if intent.status == "completed" and not marked:
            await self._uncertain(intent)
        if intent.action_type == "close":
            if marked:
                if state in _CLOSED_STATES:
                    return True
                await self._uncertain(intent)
            if state in _CLOSED_STATES:
                await self._uncertain(intent)
        else:
            if state in _CLOSED_STATES:
                await self._uncertain(intent)
            if marked:
                if current.state != intent.expected_state:
                    await self._uncertain(intent)
                return True
        if (
            current.state != intent.expected_state
            or current.work_notes != intent.expected_work_notes
        ):
            await self._uncertain(intent)
        return False

    async def _complete_intent(
        self, intent: TicketIntent, current: Ticket
    ) -> Ticket:
        if intent.status != "completed":
            await self._intents().complete_ticket_intent(
                intent.idempotency_key,
                current,
                provider_reference=intent.provider_reference,
            )
        return current

    async def _record_attempt(self, intent: TicketIntent) -> TicketIntent:
        if intent.attempts >= self._max_attempts:
            await self._uncertain(intent)
        return await self._intents().record_ticket_intent_attempt(
            intent.idempotency_key
        )

    async def _execute_intent(
        self,
        intent: TicketIntent,
        current: Ticket,
        identity: VerifiedIdentity,
        write: Callable[[TicketIntent], Awaitable[Ticket]],
    ) -> Ticket:
        if await self._already_applied(intent, current):
            return await self._complete_intent(intent, current)
        intent = await self._record_attempt(intent)

        # Re-read after recording the attempt and immediately before the external write.
        current = await self._servicenow.get_ticket(intent.ticket_id)
        if await self._already_applied(intent, current):
            return await self._complete_intent(intent, current)
        await self._require_ownership(identity, intent.ticket_id)
        try:
            updated = await write(intent)
        except GatewayStateError:
            await self._uncertain(intent)
        return await self._complete_intent(intent, updated)

    async def _update_intent(
        self,
        call_id: UUID,
        ticket_id: str,
        request: TicketUpdate,
        identity: VerifiedIdentity,
        idempotency_key: str,
    ) -> Ticket:
        current = await self._servicenow.get_ticket(ticket_id)
        intent = await self._prepare_intent(
            call_id=call_id,
            ticket_id=ticket_id,
            action="update",
            idempotency_key=idempotency_key,
            current=current,
            reason=request.work_notes,
            evidence=None,
        )

        async def write(selected: TicketIntent) -> Ticket:
            marked = _marked_notes(
                idempotency_key,
                request.work_notes or "",
                selected.expected_work_notes,
            )
            return await self._servicenow.update_ticket(
                ticket_id,
                request.model_copy(update={"work_notes": marked}),
            )

        return await self._execute_intent(intent, current, identity, write)

    async def _escalate_intent(
        self,
        call_id: UUID,
        ticket_id: str,
        reason: str,
        identity: VerifiedIdentity,
        idempotency_key: str,
    ) -> Ticket:
        current = await self._servicenow.get_ticket(ticket_id)
        intent = await self._prepare_intent(
            call_id=call_id,
            ticket_id=ticket_id,
            action="escalate",
            idempotency_key=idempotency_key,
            current=current,
            reason=reason,
            evidence=None,
        )

        async def write(selected: TicketIntent) -> Ticket:
            marked = _marked_notes(
                idempotency_key, reason, selected.expected_work_notes
            )
            return await self._servicenow.escalate_ticket(ticket_id, marked)

        return await self._execute_intent(intent, current, identity, write)

    async def _close_intent(
        self,
        call_id: UUID,
        ticket_id: str,
        evidence: ConsentEvidence,
        summary: CallSummary,
        identity: VerifiedIdentity,
        idempotency_key: str,
    ) -> Ticket:
        current = await self._servicenow.get_ticket(ticket_id)
        intent = await self._prepare_intent(
            call_id=call_id,
            ticket_id=ticket_id,
            action="close",
            idempotency_key=idempotency_key,
            current=current,
            reason=None,
            evidence=evidence,
        )

        async def write(selected: TicketIntent) -> Ticket:
            marked = _marked_notes(
                idempotency_key,
                summary.summary,
                selected.expected_work_notes,
            )
            return await self._servicenow.close_ticket(
                ticket_id,
                marked,
                expected_state=selected.expected_state,
            )

        return await self._execute_intent(intent, current, identity, write)

    async def _authorize(
        self, session: CallSession, action: CallAction
    ) -> VerifiedIdentity:
        """Check the session's scope and expiry locally, then revalidate with the authorizer."""

        if action.value not in session.allowed_actions:
            raise TicketActionNotAllowedError("call action is not allowed")
        expires_at = session.expires_at
        if (
            expires_at.tzinfo is None
            or expires_at.astimezone(UTC) <= datetime.now(UTC)
        ):
            raise TicketSessionExpiredError("call session is not valid")
        return await self._authorizer.authorize(session, action)

    async def _require_ownership(
        self, identity: VerifiedIdentity, ticket_id: str
    ) -> None:
        """Check ownership through the gateway's verified-subject scope before any write."""

        tickets = await self._servicenow.list_tickets(identity.subject)
        if all(ticket.ticket_id != ticket_id for ticket in tickets):
            raise TicketOwnershipError("ticket access is not allowed")
