"""Audited, fail-closed operator work notes and escalations (plan task 5).

A pending TicketIntent and its linked audit event commit before any provider write. The provider
payload carries a stable ``[dda-operator:<key>]`` marker and preserves baseline work notes. A
retry never blindly repeats a write: completed keys return their stored result, while pending or
failed keys are reconciled against a fresh ticket read and either completed from an observed
marker or preserved as failed/review. There is intentionally no operator close-ticket method.
"""

from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from dda_call_center.adapters.base import (
    GatewayError,
    GatewayStateError,
    ServiceNowGateway,
)
from dda_call_center.models import Ticket, TicketIntent, TicketUpdate
from dda_call_center.operator.models import OperatorActionResult, OperatorAuditEvent
from dda_call_center.operator.repository import (
    OperatorActionRecord,
    OperatorActionRepository,
)
from dda_call_center.operator.session import OperatorPrincipal
from dda_call_center.repositories import CallRepository
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

OperatorAction = Literal["work_note", "escalation"]
OperatorActionStatus = Literal["completed", "failed", "review"]
_ActionStoreStatus = Literal["pending", "completed", "failed", "review"]
_ACTION_PREFIX = {"work_note": "work-note", "escalation": "escalation"}
_STORE_STATUSES = frozenset({"pending", "completed", "failed", "review"})


class OperatorActionError(RuntimeError):
    """Base class for value-free operator action failures."""


class OperatorActionValidationError(OperatorActionError):
    """The note, reason, ticket ID, or idempotency header is invalid."""


class OperatorActionKeyConflict(OperatorActionError):
    """An idempotency key is already bound to different action ownership fields."""


class OperatorActionAuthorizationError(OperatorActionError):
    """The authenticated principal does not have the operator role."""


class OperatorActionCallNotFound(OperatorActionError):
    """The call associated with a new action does not exist."""


class OperatorActionProviderError(OperatorActionError):
    """The initial ticket read failed before an intent could be persisted."""


def operator_action_marker(idempotency_key: str) -> str:
    return f"[dda-operator:{idempotency_key}]"


def _clean(value: str, field: str, maximum: int) -> str:
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= maximum:
        raise OperatorActionValidationError(f"operator {field} is invalid")
    return cleaned


def _marked_notes(key: str, text: str, baseline: str | None) -> str:
    suffix = f"\n{baseline}" if baseline else ""
    return f"{operator_action_marker(key)}\n{text}{suffix}"


def _has_marker(ticket: Ticket, key: str) -> bool:
    return ticket.work_notes is not None and operator_action_marker(key) in ticket.work_notes


def _stored_ticket(record: OperatorActionRecord) -> Ticket | None:
    if record.intent.result is None:
        return None
    try:
        return Ticket.model_validate(record.intent.result)
    except ValidationError:
        raise OperatorActionError("operator action result is invalid") from None


class OperatorTicketService:
    def __init__(self, session: AsyncSession, servicenow: ServiceNowGateway) -> None:
        self._repository = OperatorActionRepository(session)
        self._calls = CallRepository(session)
        self._servicenow = servicenow

    async def add_work_note(
        self,
        principal: OperatorPrincipal,
        call_id: UUID,
        ticket_id: str,
        note: str,
        reason: str,
        idempotency_key: str,
    ) -> OperatorActionResult:
        cleaned_note = _clean(note, "work note", 4000)
        cleaned_reason = _clean(reason, "reason", 500)
        header = _clean(idempotency_key, "idempotency key", 255)
        return await self._execute(
            principal,
            call_id,
            ticket_id,
            "work_note",
            cleaned_reason,
            header,
            note=cleaned_note,
        )

    async def escalate_ticket(
        self,
        principal: OperatorPrincipal,
        call_id: UUID,
        ticket_id: str,
        reason: str,
        idempotency_key: str,
    ) -> OperatorActionResult:
        cleaned_reason = _clean(reason, "reason", 500)
        header = _clean(idempotency_key, "idempotency key", 255)
        return await self._execute(
            principal,
            call_id,
            ticket_id,
            "escalation",
            cleaned_reason,
            header,
        )

    async def _execute(
        self,
        principal: OperatorPrincipal,
        call_id: UUID,
        ticket_id: str,
        action: OperatorAction,
        reason: str,
        header: str,
        *,
        note: str | None = None,
    ) -> OperatorActionResult:
        if principal.role != "operator":
            raise OperatorActionAuthorizationError("operator role is not authorized")
        cleaned_ticket_id = _clean(ticket_id, "ticket ID", 255)
        key = f"operator:{_ACTION_PREFIX[action]}:{header}"
        # The raw header is at most 255 characters and the computed prefix adds at most 20
        # (operator:escalation:), so the persistence columns are VARCHAR(275). Fail before a
        # provider read or write rather than leaking a database error for an overlong key.
        if len(key) > 275:
            raise OperatorActionValidationError("operator idempotency key is invalid")

        existing = await self._repository.get_action(key)
        if existing is not None:
            self._verify_binding(existing, principal, call_id, cleaned_ticket_id, action)
            return await self._resume(existing, action)

        if await self._calls.get(call_id) is None:
            raise OperatorActionCallNotFound("operator call not found")
        try:
            current = await self._servicenow.get_ticket(cleaned_ticket_id)
        except GatewayError:
            raise OperatorActionProviderError(
                "operator ticket provider read failed"
            ) from None

        now = datetime.now(UTC)
        intent = TicketIntent(
            idempotency_key=key,
            call_id=call_id,
            ticket_id=cleaned_ticket_id,
            action_type=action,
            expected_state=current.state,
            expected_work_notes=current.work_notes,
            status="pending",
            reason=reason,
            attempts=1,
            last_attempt_at=now,
        )
        event = OperatorAuditEvent(
            operator_id=principal.operator_id,
            action=action,
            call_id=call_id,
            ticket_id=cleaned_ticket_id,
            reason=reason,
            idempotency_key=key,
            status="pending",
            created_at=now,
        )
        record = await self._repository.create_action_with_audit(intent, event)
        self._verify_binding(record, principal, call_id, cleaned_ticket_id, action)
        if not record.created:
            # A concurrent creator won the unique key race. Only reconcile its intent; this
            # request must never become a second provider writer.
            return await self._resume(record, action)
        return await self._write_new(record, action, reason, note)

    @staticmethod
    def _verify_binding(
        record: OperatorActionRecord,
        principal: OperatorPrincipal,
        call_id: UUID,
        ticket_id: str,
        action: OperatorAction,
    ) -> None:
        intent = record.intent
        audit = record.audit
        if (
            intent.call_id != call_id
            or intent.ticket_id != ticket_id
            or intent.action_type != action
            or audit.call_id != call_id
            or audit.ticket_id != ticket_id
            or audit.action != action
            or audit.operator_id != principal.operator_id
        ):
            raise OperatorActionKeyConflict("operator action key is already bound")
        if intent.reason != audit.reason:
            raise OperatorActionError("operator action state is invalid")

    @staticmethod
    def _status(record: OperatorActionRecord) -> _ActionStoreStatus:
        status = record.intent.status
        if status != record.audit.status or status not in _STORE_STATUSES:
            raise OperatorActionError("operator action state is invalid")
        return cast(_ActionStoreStatus, status)

    def _public_result(
        self,
        record: OperatorActionRecord,
        action: OperatorAction,
        ticket: Ticket | None = None,
    ) -> OperatorActionResult:
        status = self._status(record)
        if status == "pending":
            raise OperatorActionError("operator action state is invalid")
        selected = _stored_ticket(record) if status == "completed" else ticket
        if status != "completed" and selected is None:
            selected = _stored_ticket(record)
        if status == "completed" and selected is None:
            raise OperatorActionError("operator action result is invalid")
        return OperatorActionResult(
            idempotency_key=record.intent.idempotency_key,
            action=action,
            status=cast(OperatorActionStatus, status),
            ticket=selected,
        )

    async def _resume(
        self, record: OperatorActionRecord, action: OperatorAction
    ) -> OperatorActionResult:
        status = self._status(record)
        if status in {"completed", "review"}:
            # Completed results come only from Postgres. Review is terminal and never triggers
            # another provider call, including a read that could be mistaken for a retry.
            return self._public_result(record, action)
        return await self._reconcile(record, action)

    async def _fail(
        self,
        record: OperatorActionRecord,
        action: OperatorAction,
        status: Literal["failed", "review"],
        ticket: Ticket | None = None,
    ) -> OperatorActionResult:
        updated = await self._repository.fail_action(
            record.intent.idempotency_key, status
        )
        return self._public_result(updated, action, ticket)

    async def _reconcile(
        self, record: OperatorActionRecord, action: OperatorAction
    ) -> OperatorActionResult:
        try:
            current = await self._servicenow.get_ticket(record.intent.ticket_id)
        except GatewayError:
            status: Literal["failed", "review"] = (
                "failed" if self._status(record) == "failed" else "review"
            )
            return await self._fail(record, action, status)
        return await self._reconcile_current(record, action, current)

    async def _reconcile_current(
        self,
        record: OperatorActionRecord,
        action: OperatorAction,
        current: Ticket,
    ) -> OperatorActionResult:
        key = record.intent.idempotency_key
        if self._is_applied(record, current):
            completed = await self._repository.complete_action(key, current)
            return self._public_result(completed, action)
        if (
            _has_marker(current, key)
            or current.state != record.intent.expected_state
            or current.work_notes != record.intent.expected_work_notes
        ):
            return await self._fail(record, action, "review", current)
        if self._status(record) == "failed":
            # The earlier failure remains visible, but this retry still performs no write.
            return self._public_result(record, action, current)
        # A pending crash with no observed marker is uncertain even when the baseline looks
        # unchanged. Review is safer than guessing that the provider did not apply the write.
        return await self._fail(record, action, "review", current)

    @staticmethod
    def _is_applied(record: OperatorActionRecord, ticket: Ticket) -> bool:
        notes = ticket.work_notes
        baseline = record.intent.expected_work_notes
        return bool(
            notes
            and _has_marker(ticket, record.intent.idempotency_key)
            and ticket.state == record.intent.expected_state
            and (not baseline or notes.endswith(f"\n{baseline}"))
        )

    async def _write_new(
        self,
        record: OperatorActionRecord,
        action: OperatorAction,
        reason: str,
        note: str | None,
    ) -> OperatorActionResult:
        key = record.intent.idempotency_key
        ticket_id = record.intent.ticket_id
        try:
            current = await self._servicenow.get_ticket(ticket_id)
        except GatewayError:
            return await self._fail(record, action, "review")
        if (
            _has_marker(current, key)
            or current.state != record.intent.expected_state
            or current.work_notes != record.intent.expected_work_notes
        ):
            return await self._reconcile_current(record, action, current)

        marked = _marked_notes(
            key,
            note if action == "work_note" and note is not None else reason,
            record.intent.expected_work_notes,
        )
        try:
            if action == "work_note":
                updated = await self._servicenow.update_ticket(
                    ticket_id, TicketUpdate(work_notes=marked)
                )
            else:
                updated = await self._servicenow.escalate_ticket(ticket_id, marked)
        except GatewayStateError:
            return await self._fail(record, action, "review")
        except GatewayError:
            return await self._fail(record, action, "failed")

        if self._is_applied(record, updated):
            completed = await self._repository.complete_action(key, updated)
            return self._public_result(completed, action)
        # A malformed or ambiguous provider response is reconciled by reads only, never by a
        # second write. This also covers a provider that applied the marker but returned stale data.
        return await self._reconcile(record, action)
