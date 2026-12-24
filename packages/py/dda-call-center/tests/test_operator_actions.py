"""Fail-closed, audited operator ticket-action tests (plan task 5).

All provider writes use the injectable synthetic ServiceNow mock and all persistence uses a
 disposable loopback Postgres database. No real ticket, identity, or credential is used.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from db.models.dda_call_center import TicketAction
from db.models.operator_audit_event import OperatorAuditEvent as OperatorAuditEventRow
from dda_call_center.adapters.base import GatewayTimeoutError
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import Ticket, TicketIntent, TicketUpdate
from dda_call_center.operator.actions import (
    OperatorActionKeyConflict,
    OperatorActionValidationError,
    OperatorTicketService,
    operator_action_marker,
)
from dda_call_center.operator.models import OperatorAuditEvent
from dda_call_center.operator.repository import (
    OperatorActionRepository,
    OperatorRepositoryError,
)
from dda_call_center.operator.session import OperatorPrincipal
from pg_support import create_call
from pg_support import database_url as database_url
from pg_support import sessions as sessions
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

TICKET_ID = "INC-OPERATOR-0001"
BASELINE_NOTES = "Synthetic baseline work note"
ORIGINAL_REASON = "Synthetic operator reason"


class CrashSimulation(BaseException):
    """Simulate a process crash after the provider applied a write."""


class CrashingGateway(MockServiceNowGateway):
    def __init__(self, action: str) -> None:
        super().__init__([_ticket()])
        self.action = action
        self.crashed = False

    def _crash_once(self) -> None:
        if not self.crashed:
            self.crashed = True
            raise CrashSimulation()

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        result = await super().update_ticket(ticket_id, request)
        if self.action == "work_note":
            self._crash_once()
        return result

    async def escalate_ticket(self, ticket_id: str, reason: str) -> Ticket:
        result = await super().escalate_ticket(ticket_id, reason)
        if self.action == "escalation":
            self._crash_once()
        return result


class WriteFailingGateway(MockServiceNowGateway):
    def __init__(self) -> None:
        super().__init__([_ticket()])

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        self.update_calls.append((ticket_id, request))
        raise GatewayTimeoutError("synthetic provider timeout")

    def replace_notes(self, notes: str) -> None:
        self._tickets[TICKET_ID] = _ticket(work_notes=notes)


def _ticket(*, work_notes: str | None = BASELINE_NOTES) -> Ticket:
    return Ticket(
        ticket_id=TICKET_ID,
        subject="Synthetic operator ticket",
        description="Synthetic provider description",
        state="open",
        work_notes=work_notes,
    )


def _principal(*, operator_id: str = "synthetic-operator") -> OperatorPrincipal:
    return OperatorPrincipal(
        session_id=uuid.uuid4(),
        operator_id=operator_id,
        role="operator",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def _key(action: str, header: str = "synthetic-retry") -> str:
    prefix = "work-note" if action == "work_note" else "escalation"
    return f"operator:{prefix}:{header}"


async def _invoke(
    service: OperatorTicketService,
    action: str,
    *,
    call_id: uuid.UUID,
    ticket_id: str = TICKET_ID,
    principal: OperatorPrincipal | None = None,
    header: str = "synthetic-retry",
    note: str = "Synthetic work note",
    reason: str = ORIGINAL_REASON,
):  # type: ignore[no-untyped-def]
    selected = principal or _principal()
    if action == "work_note":
        return await service.add_work_note(
            selected, call_id, ticket_id, note, reason, header
        )
    return await service.escalate_ticket(
        selected, call_id, ticket_id, reason, header
    )


def _pending_intent(call_id: uuid.UUID, key: str) -> TicketIntent:
    return TicketIntent(
        idempotency_key=key,
        call_id=call_id,
        ticket_id=TICKET_ID,
        action_type="work_note",
        expected_state="open",
        expected_work_notes=BASELINE_NOTES,
        reason=ORIGINAL_REASON,
        status="pending",
    )


def _pending_audit(call_id: uuid.UUID, key: str) -> OperatorAuditEvent:
    return OperatorAuditEvent(
        operator_id="synthetic-operator",
        action="work_note",
        call_id=call_id,
        ticket_id=TICKET_ID,
        reason=ORIGINAL_REASON,
        idempotency_key=key,
        status="pending",
    )


async def _stored_action(
    sessions: async_sessionmaker[AsyncSession], key: str
):  # type: ignore[no-untyped-def]
    async with sessions() as session:
        return await OperatorActionRepository(session).get_action(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["work_note", "escalation"])
async def test_retry_after_provider_success_does_not_duplicate_write(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    action: str,
) -> None:
    call = await create_call(sessions)
    gateway = CrashingGateway(action)
    header = f"crash-{action}"
    key = _key(action, header)

    async with sessions() as session:
        with pytest.raises(CrashSimulation):
            await _invoke(
                OperatorTicketService(session, gateway),
                action,
                call_id=call.id,
                header=header,
            )

    pending = await _stored_action(sessions, key)
    assert pending is not None
    assert pending.intent.status == "pending"
    assert pending.audit.status == "pending"
    assert pending.intent.reason == ORIGINAL_REASON
    assert pending.audit.reason == ORIGINAL_REASON
    marked = (await gateway.get_ticket(TICKET_ID)).work_notes or ""
    assert marked.count(operator_action_marker(key)) == 1
    assert BASELINE_NOTES in marked

    async with sessions() as session:
        result = await _invoke(
            OperatorTicketService(session, gateway),
            action,
            call_id=call.id,
            header=header,
        )

    assert result.idempotency_key == key
    assert result.action == action
    assert result.status == "completed"
    assert result.ticket is not None
    assert result.ticket.work_notes is not None
    assert result.ticket.work_notes.count(operator_action_marker(key)) == 1
    assert BASELINE_NOTES in result.ticket.work_notes
    writes = (
        gateway.update_calls if action == "work_note" else gateway.escalate_calls
    )
    assert len(writes) == 1
    completed = await _stored_action(sessions, key)
    assert completed is not None
    assert completed.intent.status == "completed"
    assert completed.audit.status == "completed"
    assert completed.intent.reason == ORIGINAL_REASON
    assert completed.audit.reason == ORIGINAL_REASON


@pytest.mark.asyncio
async def test_provider_failure_preserves_review_without_blind_retry(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call = await create_call(sessions)
    gateway = WriteFailingGateway()
    key = _key("work_note", "provider-failure")

    async with sessions() as session:
        failed = await _invoke(
            OperatorTicketService(session, gateway),
            "work_note",
            call_id=call.id,
            header="provider-failure",
        )
    assert failed.status == "failed"
    stored = await _stored_action(sessions, key)
    assert stored is not None
    assert stored.intent.status == "failed"
    assert stored.audit.status == "failed"
    assert stored.intent.reason == ORIGINAL_REASON
    assert stored.audit.reason == ORIGINAL_REASON

    # A concurrent change makes the uncertain outcome a review conflict. Neither this
    # retry nor a later one may blindly repeat the provider write or replace the reason.
    gateway.replace_notes("Concurrent human notes")
    async with sessions() as session:
        review = await _invoke(
            OperatorTicketService(session, gateway),
            "work_note",
            call_id=call.id,
            header="provider-failure",
            reason="A replacement reason must not be persisted",
        )
        again = await _invoke(
            OperatorTicketService(session, gateway),
            "work_note",
            call_id=call.id,
            header="provider-failure",
        )

    assert review.status == "review"
    assert again.status == "review"
    assert len(gateway.update_calls) == 1
    stored = await _stored_action(sessions, key)
    assert stored is not None
    assert stored.intent.status == "review"
    assert stored.audit.status == "review"
    assert stored.intent.reason == ORIGINAL_REASON
    assert stored.audit.reason == ORIGINAL_REASON


@pytest.mark.asyncio
async def test_action_creation_rolls_back_intent_and_audit_atomically(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = await create_call(sessions)
    key = _key("work_note", "atomic-create")
    async with sessions() as session:
        repository = OperatorActionRepository(session)

        async def fail_commit() -> None:
            raise SQLAlchemyError("synthetic commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(OperatorRepositoryError):
            await repository.create_action_with_audit(
                _pending_intent(call.id, key), _pending_audit(call.id, key)
            )

    async with sessions() as session:
        intent = await session.scalar(
            select(TicketAction).where(TicketAction.idempotency_key == key)
        )
        audit = await session.scalar(
            select(OperatorAuditEventRow).where(
                OperatorAuditEventRow.idempotency_key == key
            )
        )
    assert intent is None
    assert audit is None


@pytest.mark.asyncio
async def test_action_completion_rolls_back_intent_and_audit_atomically(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = await create_call(sessions)
    key = _key("work_note", "atomic-complete")
    async with sessions() as session:
        await OperatorActionRepository(session).create_action_with_audit(
            _pending_intent(call.id, key), _pending_audit(call.id, key)
        )

    async with sessions() as session:
        repository = OperatorActionRepository(session)

        async def fail_commit() -> None:
            raise SQLAlchemyError("synthetic commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(OperatorRepositoryError):
            await repository.complete_action(key, _ticket())

    pending = await _stored_action(sessions, key)
    assert pending is not None
    assert pending.intent.status == "pending"
    assert pending.audit.status == "pending"
    assert pending.intent.result is None
    assert pending.intent.reason == ORIGINAL_REASON
    assert pending.audit.reason == ORIGINAL_REASON


@pytest.mark.asyncio
async def test_blank_reason_and_invalid_lengths_fail_before_provider_writes(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    invalid = [
        {"note": "   ", "reason": ORIGINAL_REASON, "header": "blank-note"},
        {"note": "Valid note", "reason": " \n ", "header": "blank-reason"},
        {"note": "x" * 4001, "reason": ORIGINAL_REASON, "header": "long-note"},
        {"note": "Valid note", "reason": "x" * 501, "header": "long-reason"},
        {"note": "Valid note", "reason": ORIGINAL_REASON, "header": "   "},
        {"note": "Valid note", "reason": ORIGINAL_REASON, "header": "x" * 256},
    ]
    async with sessions() as session:
        service = OperatorTicketService(session, gateway)
        for values in invalid:
            with pytest.raises(OperatorActionValidationError) as exc_info:
                await _invoke(
                    service,
                    "work_note",
                    call_id=call.id,
                    **values,
                )
            message = str(exc_info.value)
            assert str(call.id) not in message
            assert TICKET_ID not in message
            assert values["header"] not in message
            assert values["reason"] not in message

    assert gateway.get_calls == []
    assert gateway.update_calls == []
    assert gateway.escalate_calls == []


@pytest.mark.asyncio
async def test_cross_call_ticket_and_operator_key_mismatches_are_value_free(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    first_call = await create_call(sessions)
    second_call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    header = "bound-key"
    key = _key("work_note", header)
    async with sessions() as session:
        await _invoke(
            OperatorTicketService(session, gateway),
            "work_note",
            call_id=first_call.id,
            header=header,
        )

    attempts = [
        (second_call.id, TICKET_ID, _principal()),
        (first_call.id, "INC-DIFFERENT", _principal()),
        (first_call.id, TICKET_ID, _principal(operator_id="other-operator")),
    ]
    for call_id, ticket_id, principal in attempts:
        async with sessions() as session:
            with pytest.raises(OperatorActionKeyConflict) as exc_info:
                await _invoke(
                    OperatorTicketService(session, gateway),
                    "work_note",
                    call_id=call_id,
                    ticket_id=ticket_id,
                    principal=principal,
                    header=header,
                )
            message = str(exc_info.value)
            for value in (
                str(call_id),
                ticket_id,
                principal.operator_id,
                key,
                ORIGINAL_REASON,
            ):
                assert value not in message

    assert len(gateway.update_calls) == 1
    stored = await _stored_action(sessions, key)
    assert stored is not None
    assert stored.intent.call_id == first_call.id
    assert stored.intent.ticket_id == TICKET_ID
    assert stored.audit.operator_id == "synthetic-operator"


@pytest.mark.asyncio
async def test_completed_key_returns_original_result_without_provider_calls(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    async with sessions() as session:
        first = await _invoke(
            OperatorTicketService(session, gateway),
            "work_note",
            call_id=call.id,
            header="  completed-key  ",
        )
    assert first.ticket is not None
    gateway.update_calls.clear()
    gateway.get_calls.clear()

    async with sessions() as session:
        repeated = await _invoke(
            OperatorTicketService(session, gateway),
            "work_note",
            call_id=call.id,
            header="  completed-key  ",
            note="A different note must not replace the original",
            reason="A different reason must not replace the original",
        )

    assert repeated == first
    assert gateway.update_calls == []
    assert gateway.get_calls == []
    stored = await _stored_action(sessions, _key("work_note", "completed-key"))
    assert stored is not None
    assert stored.audit.reason == ORIGINAL_REASON


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["work_note", "escalation"])
async def test_maximum_length_header_key_persists_for_both_actions(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    action: str,
) -> None:
    """The approved 255-character raw header must persist end to end.

    The computed key is `operator:work-note:<header>` (274 characters) or
    `operator:escalation:<header>` (275 characters), so both persistence columns must hold
    the full computed key exactly; a retry with the same header returns the original result
    without a second provider write.
    """
    call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    header = "x" * 255
    key = _key(action, header)
    assert len(key) == (274 if action == "work_note" else 275)

    async with sessions() as session:
        result = await _invoke(
            OperatorTicketService(session, gateway),
            action,
            call_id=call.id,
            header=header,
        )

    assert result.status == "completed"
    assert result.idempotency_key == key
    stored = await _stored_action(sessions, key)
    assert stored is not None
    assert stored.intent.idempotency_key == key
    assert stored.audit.idempotency_key == key
    assert stored.intent.status == "completed"
    assert stored.audit.status == "completed"

    async with sessions() as session:
        widths = await session.execute(
            text(
                "SELECT table_name, character_maximum_length FROM information_schema.columns "
                "WHERE table_name IN ('ticket_actions', 'operator_audit_events') "
                "AND column_name = 'idempotency_key' ORDER BY table_name"
            )
        )
        assert dict(widths.all()) == {
            "operator_audit_events": 275,
            "ticket_actions": 275,
        }

    writes = gateway.update_calls if action == "work_note" else gateway.escalate_calls
    assert len(writes) == 1
    async with sessions() as session:
        repeated = await _invoke(
            OperatorTicketService(session, gateway),
            action,
            call_id=call.id,
            header=header,
        )
    assert repeated == result
    assert len(writes) == 1


def test_operator_ticket_service_has_no_close_method() -> None:
    assert not hasattr(OperatorTicketService, "close_ticket")
    assert not hasattr(OperatorTicketService, "close")
