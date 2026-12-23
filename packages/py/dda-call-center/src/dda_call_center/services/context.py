"""Single-use call-context exchange and backend-enforced Call API authorization.

Task 3's atomic ``consume_context_token`` is the only way this module creates a call session.
Exchange requires a verified backend identity and an ``inbound`` or ``authenticated`` call, then
explicitly transitions that call to ``active``. Every later operation looks up the current session
row and revalidates its expiry, the call's ``active`` state, the verified identity, and the current
action scope. Caller-supplied identity and ticket ownership are never accepted.

The only authenticated call-state transitions are ``active -> transferred`` (``transfer_call``) and
``active -> ended`` (``hang_up``). Ticket mutations and closure-response recording leave the call
``active``; no operation in this module closes a ticket.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from db import metadata
from db.models.dda_call_center import Call, CallIdentity
from db.models.dda_call_center import CallSession as CallSessionRow
from dda_call_center.adapters.base import ServiceNowGateway
from dda_call_center.models import CallRecord, DTO, Ticket, VerifiedIdentity
from dda_call_center.tokens import (
    InvalidTokenError,
    TokenStorageError,
    consume_context_token,
)
from pydantic import Field
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

_EXCHANGEABLE_STATES = ("inbound", "authenticated")
_ACTIVE_STATE = "active"


class CallAction(StrEnum):
    """The complete set of actions that may be authorized by a call session."""

    LIST_CALLER_TICKETS = "list_caller_tickets"
    GET_TICKET_DETAILS = "get_ticket_details"
    CREATE_TICKET = "create_ticket"
    UPDATE_TICKET = "update_ticket"
    ESCALATE_TICKET = "escalate_ticket"
    RECORD_CLOSURE_RESPONSE = "record_closure_response"
    TRANSFER_CALL = "transfer_call"
    HANG_UP = "hang_up"


class ContextIdentity(DTO):
    """The minimum verified identity exposed to the voice agent."""

    subject: str = Field(min_length=1)
    full_name: str | None = Field(default=None, min_length=1)


class CallContext(DTO):
    """Minimum authorized context returned once by ``get_call_context``."""

    call_session_id: str = Field(min_length=1, repr=False)
    identity: ContextIdentity
    language: str = Field(min_length=1)
    tickets: list[Ticket]
    sentiment: str | None = Field(default=None, min_length=1)
    allowed_actions: tuple[CallAction, ...]


@dataclass(frozen=True)
class AuthorizedCall:
    """Backend-derived authorization data shared by routes, never accepted from callers."""

    call: CallRecord
    identity: VerifiedIdentity


class ContextError(RuntimeError):
    """Base class for value-free context and authorization failures."""


class ContextTokenError(ContextError):
    """The context token is invalid, expired, or already consumed."""


class UnauthenticatedCallError(ContextError):
    """The caller did not present a valid call-session credential."""


class SessionExpiredError(ContextError):
    """The call session is expired or has an invalid expiry timestamp."""


class CallStateError(ContextError):
    """The backend call state does not permit the requested operation."""


class UnverifiedIdentityError(ContextError):
    """The backend has no verified identity for the call."""


class ActionNotAllowedError(ContextError):
    """The action is outside the allowlist or the session's current scope."""


class TicketAccessDeniedError(ContextError):
    """The ticket is not in the verified caller's backend-scoped ticket list."""


class ContextStorageError(ContextError):
    """The backend authorization check failed without exposing storage details."""


class ContextConfigurationError(ContextError):
    """An operation that needs ServiceNow was called without its gateway."""


def _now() -> datetime:
    return datetime.now(UTC)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _normalized_action(action: CallAction | str) -> CallAction:
    try:
        return action if isinstance(action, CallAction) else CallAction(action)
    except ValueError:
        raise ActionNotAllowedError("call action is not allowed") from None


def _sentiment(tickets: list[Ticket]) -> str | None:
    """Use an existing ServiceNow sentiment field only; classification belongs to Task 7."""

    return next((ticket.sentiment for ticket in tickets if ticket.sentiment), None)


class CallContextService:
    """Exchange context tokens and authorize operations against current Postgres state."""

    def __init__(
        self, session: AsyncSession, servicenow: ServiceNowGateway | None = None
    ) -> None:
        self._session = session
        self._servicenow = servicenow

    def _gateway(self) -> ServiceNowGateway:
        if self._servicenow is None:
            raise ContextConfigurationError("ServiceNow is not configured")
        return self._servicenow

    async def exchange_context(self, token: str) -> CallContext:
        """Consume a token exactly once and return minimum context for its verified call."""

        try:
            call_session = await consume_context_token(token)
        except InvalidTokenError:
            raise ContextTokenError("call context token is not valid") from None
        except TokenStorageError:
            raise ContextStorageError("call context storage failed") from None

        now = _now()
        if call_session.expires_at.tzinfo is None or call_session.expires_at.astimezone(
            UTC
        ) <= now:
            raise SessionExpiredError("call session is not valid")

        call_columns = metadata.tables["calls"].c
        identity_columns = metadata.tables["call_identities"].c
        try:
            result = await self._session.execute(
                select(Call, CallIdentity)
                .join(CallIdentity, identity_columns.call_id == call_columns.id)
                .where(call_columns.id == call_session.call_id)
            )
            row = result.first()
            if row is None:
                await self._session.rollback()
                raise UnverifiedIdentityError("call identity is not verified")
            call_row, identity_row = row
            if call_row.state not in _EXCHANGEABLE_STATES:
                await self._session.rollback()
                raise CallStateError("call state does not allow context exchange")
            identity = VerifiedIdentity.model_validate(
                identity_row, from_attributes=True
            )
            language = call_row.language

            # The gateway contract scopes this list to the verified subject. No caller-supplied
            # subject or ticket owner is consulted. Transport failures propagate as gateway errors.
            try:
                tickets = await self._gateway().list_tickets(identity.subject)
            except Exception:
                await self._session.rollback()
                raise

            # The conditional update makes the inbound/authenticated -> active transition explicit
            # and prevents a second exchange from activating an already transferred or ended call.
            activated = await self._session.execute(
                update(Call)
                .where(call_columns.id == call_session.call_id)
                .where(call_columns.state.in_(_EXCHANGEABLE_STATES))
                .where(
                    select(identity_columns.id)
                    .where(identity_columns.call_id == call_columns.id)
                    .exists()
                )
                .values(state=_ACTIVE_STATE, updated_at=now)
                .returning(call_columns.id)
            )
            if activated.first() is None:
                await self._session.rollback()
                raise CallStateError("call state does not allow context exchange")
            await self._session.commit()
        except ContextError:
            await self._session.rollback()
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise ContextStorageError("call context storage failed") from None

        allowed_actions = tuple(
            action
            for action in CallAction
            if action.value in call_session.allowed_actions
        )
        return CallContext(
            call_session_id=call_session.session_id,
            identity=ContextIdentity(
                subject=identity.subject, full_name=identity.full_name
            ),
            language=language,
            tickets=tickets,
            sentiment=_sentiment(tickets),
            allowed_actions=allowed_actions,
        )

    async def require_authorized_call(
        self, session_id: str, action: CallAction | str
    ) -> AuthorizedCall:
        """Revalidate session, call, identity, and current action scope in one backend read."""

        normalized = _normalized_action(action)
        session_columns = metadata.tables["call_sessions"].c
        call_columns = metadata.tables["calls"].c
        identity_columns = metadata.tables["call_identities"].c
        try:
            result = await self._session.execute(
                select(CallSessionRow, Call, CallIdentity)
                .join(Call, call_columns.id == session_columns.call_id)
                .outerjoin(
                    CallIdentity, identity_columns.call_id == call_columns.id
                )
                .where(session_columns.session_id_hash == _digest(session_id))
            )
            row = result.first()
            if row is None:
                await self._session.rollback()
                raise UnauthenticatedCallError("call session authentication failed")
            session_row, call_row, identity_row = row

            expires_at = session_row.expires_at
            if expires_at.tzinfo is None or expires_at.astimezone(UTC) <= _now():
                await self._session.rollback()
                raise SessionExpiredError("call session is not valid")
            if call_row.state != _ACTIVE_STATE:
                await self._session.rollback()
                raise CallStateError("call state does not allow this action")
            if identity_row is None:
                await self._session.rollback()
                raise UnverifiedIdentityError("call identity is not verified")
            if normalized.value not in session_row.allowed_actions:
                await self._session.rollback()
                raise ActionNotAllowedError("call action is not allowed")

            return AuthorizedCall(
                call=CallRecord.model_validate(call_row, from_attributes=True),
                identity=VerifiedIdentity.model_validate(
                    identity_row, from_attributes=True
                ),
            )
        except ContextError:
            await self._session.rollback()
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise ContextStorageError("call context storage failed") from None

    async def require_call_session(
        self, session_id: str, action: CallAction | str
    ) -> CallRecord:
        """Plan Task 6 interface: return the call only after every authorization check passes."""

        return (await self.require_authorized_call(session_id, action)).call

    async def require_owned_ticket(
        self, identity: VerifiedIdentity, ticket_id: str
    ) -> None:
        """Check ticket access through the gateway's verified-subject scope before any get/write."""

        tickets = await self._gateway().list_tickets(identity.subject)
        if all(ticket.ticket_id != ticket_id for ticket in tickets):
            raise TicketAccessDeniedError("ticket access is not allowed")

    async def transition_call(
        self, session_id: str, action: CallAction, new_state: str
    ) -> CallRecord:
        """Apply only an authorized ``active -> transferred`` or ``active -> ended`` transition."""

        transitions = {
            CallAction.TRANSFER_CALL: ("transferred", "transferred"),
            CallAction.HANG_UP: ("ended", "completed"),
        }
        if action not in transitions or new_state != transitions[action][0]:
            raise CallStateError("call state transition is not allowed")
        authorized = await self.require_authorized_call(session_id, action)
        disposition = transitions[action][1]
        now = _now()
        call_columns = metadata.tables["calls"].c
        values: dict[str, object] = {
            "state": new_state,
            "disposition": disposition,
            "updated_at": now,
        }
        if action == CallAction.HANG_UP:
            values["ended_at"] = now
        try:
            result = await self._session.execute(
                update(Call)
                .where(call_columns.id == authorized.call.id)
                .where(call_columns.state == _ACTIVE_STATE)
                .values(**values)
                .returning(call_columns.id)
            )
            if result.first() is None:
                await self._session.rollback()
                raise CallStateError("call state transition is not allowed")
            await self._session.commit()
        except ContextError:
            await self._session.rollback()
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise ContextStorageError("call context storage failed") from None
        return authorized.call.model_copy(update=values)
