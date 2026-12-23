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

from datetime import UTC, datetime
from typing import Protocol

from dda_call_center.adapters.base import GatewayStateError, ServiceNowGateway
from dda_call_center.models import (
    CallSession,
    CallSummary,
    ConsentEvidence,
    DTO,
    Ticket,
    TicketCreate,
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
    ) -> None:
        self._servicenow = servicenow
        self._authorizer = authorizer
        self._sentiment = sentiment if sentiment is not None else SentimentService()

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
        self, ticket_id: str, request: TicketUpdate, session: CallSession
    ) -> Ticket:
        identity = await self._authorize(session, CallAction.UPDATE_TICKET)
        if request.state is not None:
            # Closure exists only in close_with_consent; update can never change state.
            raise TicketActionNotAllowedError(
                "ticket state changes are not allowed through update"
            )
        await self._require_ownership(identity, ticket_id)
        return await self._servicenow.update_ticket(ticket_id, request)

    async def escalate(
        self, ticket_id: str, reason: str, session: CallSession
    ) -> Ticket:
        identity = await self._authorize(session, CallAction.ESCALATE_TICKET)
        await self._require_ownership(identity, ticket_id)
        return await self._servicenow.escalate_ticket(ticket_id, reason)

    async def update_with_identity(
        self,
        ticket_id: str,
        request: TicketUpdate,
        *,
        identity: VerifiedIdentity,
    ) -> Ticket:
        """Post-call update with the same verified-ownership guard; state still cannot change."""

        if request.state is not None:
            raise TicketActionNotAllowedError(
                "ticket state changes are not allowed through update"
            )
        await self._require_ownership(identity, ticket_id)
        return await self._servicenow.update_ticket(ticket_id, request)

    async def escalate_with_identity(
        self, ticket_id: str, reason: str, *, identity: VerifiedIdentity
    ) -> Ticket:
        """Post-call escalation with verified ownership and no implicit closure."""

        await self._require_ownership(identity, ticket_id)
        return await self._servicenow.escalate_ticket(ticket_id, reason)

    async def close_with_consent(
        self,
        ticket_id: str,
        evidence: ConsentEvidence | None,
        summary: CallSummary,
        *,
        identity: VerifiedIdentity,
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
        current = await self._servicenow.get_ticket(ticket_id)
        try:
            return await self._servicenow.close_ticket(
                ticket_id, summary.summary, expected_state=current.state
            )
        except GatewayStateError:
            raise TicketStateError("ticket state changed before closure") from None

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
