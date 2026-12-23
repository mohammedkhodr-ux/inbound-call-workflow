"""Retry-safe ServiceNow intent and correlation-marker recovery tests."""

from typing import Any
from uuid import UUID

import pytest
from db.models.dda_call_center import CallIdentity
from dda_call_center.adapters.base import GatewayTimeoutError
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import (
    CallSummary,
    ConsentEvidence,
    Ticket,
    TicketUpdate,
    VerifiedIdentity,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.tickets import (
    ConsentRequired,
    TicketService,
    TicketStateError,
    correlation_marker,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pg_support import create_call, database_url as database_url, sessions as sessions

SUBJECT = "synthetic-uaepass-subject"
TICKET_ID = "INC0000001"


class CrashSimulation(BaseException):
    pass


class FakeAuthorizer:
    async def authorize(self, session: object, action: object) -> VerifiedIdentity:
        raise AssertionError("post-call recovery must use the verified identity directly")


class WriteFailingGateway(MockServiceNowGateway):
    def __init__(self, ticket: Ticket, failures: int) -> None:
        super().__init__([ticket], owner_subject=SUBJECT)
        self.failures = failures

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        if self.failures:
            self.update_calls.append((ticket_id, request))
            self.failures -= 1
            raise GatewayTimeoutError("synthetic write-only timeout")
        return await super().update_ticket(ticket_id, request)


class CrashingGateway(MockServiceNowGateway):
    def __init__(self, ticket: Ticket, action: str) -> None:
        super().__init__([ticket], owner_subject=SUBJECT)
        self.action = action
        self.crashed = False

    async def close_ticket(self, ticket_id: str, notes: str, expected_state: str) -> Ticket:
        result = await super().close_ticket(ticket_id, notes, expected_state)
        if self.action == "close" and not self.crashed:
            self.crashed = True
            raise CrashSimulation()
        return result

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        result = await super().update_ticket(ticket_id, request)
        if self.action == "update" and not self.crashed:
            self.crashed = True
            raise CrashSimulation()
        return result

    async def escalate_ticket(self, ticket_id: str, reason: str) -> Ticket:
        result = await super().escalate_ticket(ticket_id, reason)
        if self.action == "escalate" and not self.crashed:
            self.crashed = True
            raise CrashSimulation()
        return result


def _ticket(*, state: str = "open", work_notes: str | None = None) -> Ticket:
    return Ticket(
        ticket_id=TICKET_ID,
        subject="Synthetic ticket",
        description="Synthetic description",
        state=state,
        work_notes=work_notes,
    )


def _identity() -> VerifiedIdentity:
    return VerifiedIdentity(subject=SUBJECT)


def _summary() -> CallSummary:
    return CallSummary(
        language="en",
        summary="Synthetic grounded summary",
        disposition="closed",
        ticket_id=TICKET_ID,
    )


def _evidence() -> ConsentEvidence:
    return ConsentEvidence(
        ticket_id=TICKET_ID,
        question=f"Should I close ticket {TICKET_ID}?",
        answer="Yes",
        turn_index=1,
    )


class RepositoryProxy:
    """Opens and closes a real session per operation, like the production runtime."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    def __getattr__(self, name: str) -> Any:
        async def call(*args: Any, **kwargs: Any) -> Any:
            async with self._sessions() as session:
                return await getattr(CallRepository(session), name)(*args, **kwargs)

        return call


async def _service(
    sessions: async_sessionmaker[AsyncSession],
    call_id: UUID,
    gateway: MockServiceNowGateway,
) -> tuple[TicketService, RepositoryProxy]:
    async with sessions() as session:
        session.add(CallIdentity(call_id=call_id, subject=SUBJECT))
        await session.commit()
    repository = RepositoryProxy(sessions)
    service = TicketService(
        gateway,
        FakeAuthorizer(),
        intent_repository=repository,
        call_id=call_id,
    )
    return service, repository


@pytest.mark.asyncio
async def test_close_crash_after_provider_write_completes_without_duplicate_notes(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = CrashingGateway(_ticket(), "close")
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:close:{TICKET_ID}"

    with pytest.raises(CrashSimulation):
        await service.close_with_consent(
            TICKET_ID,
            _evidence(),
            _summary(),
            identity=_identity(),
            idempotency_key=key,
        )
    pending = await repository.get_ticket_intent(key)
    assert pending is not None
    assert pending.status == "pending"
    assert pending.attempts == 1
    assert correlation_marker(key) in (await gateway.get_ticket(TICKET_ID)).work_notes

    closed = await service.close_with_consent(
        TICKET_ID,
        _evidence(),
        _summary(),
        identity=_identity(),
        idempotency_key=key,
    )

    assert closed.state == "closed"
    assert len(gateway.close_calls) == 1
    assert closed.work_notes is not None
    assert closed.work_notes.count(correlation_marker(key)) == 1
    completed = await repository.get_ticket_intent(key)
    assert completed is not None
    assert completed.status == "completed"
    assert completed.completed_at is not None


@pytest.mark.asyncio
async def test_update_crash_after_provider_write_does_not_duplicate_notes(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = CrashingGateway(_ticket(), "update")
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:update:{TICKET_ID}"
    request = TicketUpdate(work_notes="Caller consent not proven; left open.")

    with pytest.raises(CrashSimulation):
        await service.update_with_identity(
            TICKET_ID,
            request,
            identity=_identity(),
            idempotency_key=key,
        )
    updated = await service.update_with_identity(
        TICKET_ID,
        request,
        identity=_identity(),
        idempotency_key=key,
    )

    assert updated.state == "open"
    assert len(gateway.update_calls) == 1
    assert updated.work_notes is not None
    assert updated.work_notes.count(correlation_marker(key)) == 1
    assert updated.work_notes.count("Caller consent not proven; left open.") == 1
    intent = await repository.get_ticket_intent(key)
    assert intent is not None and intent.status == "completed"


@pytest.mark.asyncio
async def test_escalation_crash_after_provider_write_is_not_repeated(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = CrashingGateway(_ticket(), "escalate")
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:escalate:{TICKET_ID}"

    with pytest.raises(CrashSimulation):
        await service.escalate_with_identity(
            TICKET_ID,
            "Synthetic human review",
            identity=_identity(),
            idempotency_key=key,
        )
    ticket = await service.escalate_with_identity(
        TICKET_ID,
        "Synthetic human review",
        identity=_identity(),
        idempotency_key=key,
    )

    assert ticket.state == "open"
    assert len(gateway.escalate_calls) == 1
    assert ticket.work_notes is not None
    assert ticket.work_notes.count(correlation_marker(key)) == 1
    intent = await repository.get_ticket_intent(key)
    assert intent is not None and intent.status == "completed"


@pytest.mark.asyncio
async def test_closed_ticket_is_never_escalated_during_retry(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket(state="closed")], owner_subject=SUBJECT)
    service, _ = await _service(sessions, call.id, gateway)

    with pytest.raises(TicketStateError):
        await service.escalate_with_identity(
            TICKET_ID,
            "Must not transition a closed ticket",
            identity=_identity(),
            idempotency_key=f"wrapup:{call.id}:escalate:{TICKET_ID}",
        )

    assert gateway.escalate_calls == []
    assert (await gateway.get_ticket(TICKET_ID)).state == "closed"


@pytest.mark.asyncio
async def test_closed_state_without_correlation_marker_is_uncertain_review(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket(state="closed")], owner_subject=SUBJECT)
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:close:{TICKET_ID}"

    with pytest.raises(TicketStateError):
        await service.close_with_consent(
            TICKET_ID,
            _evidence(),
            _summary(),
            identity=_identity(),
            idempotency_key=key,
        )

    assert gateway.close_calls == []
    intent = await repository.get_ticket_intent(key)
    assert intent is not None and intent.status == "failed"


@pytest.mark.asyncio
async def test_concurrent_note_change_is_uncertain_and_not_overwritten(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = WriteFailingGateway(_ticket(work_notes="Baseline notes"), failures=1)
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:update:{TICKET_ID}"
    with pytest.raises(GatewayTimeoutError):
        await service.update_with_identity(
            TICKET_ID,
            TicketUpdate(work_notes="Wrap-up notes"),
            identity=_identity(),
            idempotency_key=key,
        )
    gateway._tickets[TICKET_ID] = _ticket(work_notes="Concurrent human notes")

    with pytest.raises(TicketStateError):
        await service.update_with_identity(
            TICKET_ID,
            TicketUpdate(work_notes="Wrap-up notes"),
            identity=_identity(),
            idempotency_key=key,
        )

    assert len(gateway.update_calls) == 1
    assert (await gateway.get_ticket(TICKET_ID)).work_notes == "Concurrent human notes"
    intent = await repository.get_ticket_intent(key)
    assert intent is not None and intent.status == "failed"


@pytest.mark.asyncio
async def test_missing_consent_fails_before_intent_or_provider_write(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = MockServiceNowGateway([_ticket()], owner_subject=SUBJECT)
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:close:{TICKET_ID}"

    with pytest.raises(ConsentRequired):
        await service.close_with_consent(
            TICKET_ID,
            None,
            _summary(),
            identity=_identity(),
            idempotency_key=key,
        )

    assert gateway.close_calls == []
    assert await repository.get_ticket_intent(key) is None


@pytest.mark.asyncio
async def test_ticket_attempts_are_bounded_and_then_require_review(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    gateway = WriteFailingGateway(_ticket(), failures=99)
    service, repository = await _service(sessions, call.id, gateway)
    key = f"wrapup:{call.id}:update:{TICKET_ID}"

    for _ in range(3):
        with pytest.raises(GatewayTimeoutError):
            await service.update_with_identity(
                TICKET_ID,
                TicketUpdate(work_notes="Wrap-up notes"),
                identity=_identity(),
                idempotency_key=key,
            )
    with pytest.raises(TicketStateError):
        await service.update_with_identity(
            TICKET_ID,
            TicketUpdate(work_notes="Wrap-up notes"),
            identity=_identity(),
            idempotency_key=key,
        )

    assert len(gateway.update_calls) == 3
    intent = await repository.get_ticket_intent(key)
    assert intent is not None
    assert intent.status == "failed"
    assert intent.attempts == 3
