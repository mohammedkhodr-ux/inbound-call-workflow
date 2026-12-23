"""Crash-window tests for deterministic workflow and Genesys reconciliation."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from db.models.dda_call_center import Notification, WrapupOutbox
from dda_call_center.adapters.base import GatewayTimeoutError
from dda_call_center.adapters.genesys import GenesysAdapter
from dda_call_center.adapters.mocks import MockGenesysGateway
from dda_call_center.models import (
    DeliveryResult,
    GenesysDisposition,
    WebhookEventCreate,
    WorkflowExecution,
    WrapupResult,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.outbox import WrapupOutboxRepository
from dda_call_center.services.reconciler import (
    MistralWorkflowExecutionGateway,
    WrapupReconciler,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pg_support import create_call, database_url as database_url, sessions as sessions

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


class CrashSimulation(BaseException):
    """Simulates process loss; reconcilers must not swallow this as a provider error."""


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int = 31) -> None:
        self.now += timedelta(seconds=seconds)


class FakeExecutions:
    def __init__(self, result: WrapupResult, *, status: str = "COMPLETED") -> None:
        self.result = result
        self.status = status
        self.start_crash = False
        self.start_error: Exception | None = None
        self.executions: dict[str, WorkflowExecution] = {}
        self.start_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []

    async def get_execution(self, execution_id: str) -> WorkflowExecution | None:
        self.get_calls.append(execution_id)
        return self.executions.get(execution_id)

    async def start_execution(
        self, *, workflow_identifier: str, input: dict[str, Any], execution_id: str
    ) -> WorkflowExecution:
        self.start_calls.append(
            {
                "workflow_identifier": workflow_identifier,
                "input": input,
                "execution_id": execution_id,
            }
        )
        if self.start_error is not None:
            raise self.start_error
        execution = WorkflowExecution(
            execution_id=execution_id,
            status=self.status,
            result=(
                self.result.model_dump(mode="json")
                if self.status == "COMPLETED"
                else None
            ),
        )
        self.executions[execution_id] = execution
        if self.start_crash:
            raise CrashSimulation()
        return execution


class FakeGenesys:
    def __init__(self) -> None:
        self.current: GenesysDisposition | None = None
        self.failures = 0
        self.crash_after_send = False
        self.send_calls: list[tuple[GenesysDisposition, str]] = []
        self.get_calls: list[str] = []

    async def get_disposition(self, conversation_id: str) -> GenesysDisposition | None:
        self.get_calls.append(conversation_id)
        return self.current

    async def send_disposition(
        self, disposition: GenesysDisposition, idempotency_key: str
    ) -> DeliveryResult:
        self.send_calls.append((disposition, idempotency_key))
        if self.failures:
            self.failures -= 1
            raise GatewayTimeoutError("synthetic Genesys timeout")
        self.current = disposition.model_copy(
            update={"provider_reference": "synthetic-genesys-provider-1"}
        )
        if self.crash_after_send:
            raise CrashSimulation()
        return DeliveryResult(
            channel="genesys_disposition",
            idempotency_key=idempotency_key,
            state="sent",
            provider_reference="synthetic-genesys-provider-1",
        )


def _result(call_id: UUID) -> WrapupResult:
    return WrapupResult(
        call_id=call_id,
        disposition="closed",
        ticket_action="close",
        ticket_id="INC0000001",
        reason="synthetic grounded result",
    )


async def _enqueue(sessions: async_sessionmaker[AsyncSession], call) -> None:
    async with sessions() as session:
        await WrapupOutboxRepository(session).enqueue_webhook(
            WebhookEventCreate(
                provider="mistral",
                event="call_ended",
                session_id=call.mistral_session_id,
                payload_hash="synthetic-payload-hash",
            ),
            call.id,
        )


async def _outbox(sessions: async_sessionmaker[AsyncSession], call_id: UUID) -> WrapupOutbox:
    async with sessions() as session:
        row = await session.scalar(select(WrapupOutbox).where(WrapupOutbox.call_id == call_id))
    assert row is not None
    return row


async def _notification(sessions: async_sessionmaker[AsyncSession], call_id: UUID) -> Notification:
    async with sessions() as session:
        row = await session.scalar(
            select(Notification).where(
                Notification.call_id == call_id,
                Notification.channel == "genesys_disposition",
            )
        )
    assert row is not None
    return row


def _reconciler(
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
    executions: FakeExecutions,
    genesys: FakeGenesys,
    *,
    max_attempts: int = 3,
) -> WrapupReconciler:
    return WrapupReconciler(
        sessions,
        executions=executions,
        genesys=genesys,
        now=clock,
        lease_duration=timedelta(seconds=30),
        max_attempts=max_attempts,
    )


@pytest.mark.asyncio
async def test_commit_before_start_recovers_with_one_execution_and_delivery(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    genesys = FakeGenesys()
    reconciler = _reconciler(sessions, Clock(), executions, genesys)

    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    assert len(executions.start_calls) == 1
    assert executions.start_calls[0]["execution_id"] == f"dda-wrapup-{call.id}"
    assert executions.start_calls[0]["input"] == {"call_id": str(call.id), "transcript": None}
    assert len(genesys.send_calls) == 1
    row = await _outbox(sessions, call.id)
    assert row.state == "completed"
    assert row.result is not None
    notification = await _notification(sessions, call.id)
    assert notification.delivery_state == "sent"
    assert notification.provider_reference == "synthetic-genesys-provider-1"
    assert notification.delivered_at is not None
    async with sessions() as session:
        stored = await CallRepository(session).get_wrapup_result(call.id)
    assert stored == _result(call.id)


@pytest.mark.asyncio
async def test_crash_after_start_before_marked_recovers_by_querying_deterministic_execution(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    executions.start_crash = True
    genesys = FakeGenesys()
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys)

    with pytest.raises(CrashSimulation):
        await reconciler.reconcile_once()
    row = await _outbox(sessions, call.id)
    assert row.state == "pending"
    assert row.attempts == 1
    assert row.lease_token_hash is not None

    clock.advance()
    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    assert len(executions.start_calls) == 1
    assert len(executions.get_calls) >= 2
    assert len(genesys.send_calls) == 1
    assert (await _outbox(sessions, call.id)).state == "completed"


@pytest.mark.asyncio
async def test_crash_after_result_and_delivery_before_outbox_completion_does_not_duplicate(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    genesys = FakeGenesys()
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys)
    original_complete = WrapupOutboxRepository.complete
    crashed = False

    async def crash_before_complete(self, claim) -> None:
        nonlocal crashed
        if not crashed:
            crashed = True
            raise CrashSimulation()
        await original_complete(self, claim)

    monkeypatch.setattr(WrapupOutboxRepository, "complete", crash_before_complete)
    with pytest.raises(CrashSimulation):
        await reconciler.reconcile_once()
    assert (await _notification(sessions, call.id)).delivery_state == "sent"
    assert (await _outbox(sessions, call.id)).result is not None

    clock.advance()
    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    assert len(executions.start_calls) == 1
    assert len(genesys.send_calls) == 1
    assert (await _outbox(sessions, call.id)).state == "completed"
    async with sessions() as session:
        assert await CallRepository(session).get_wrapup_result(call.id) == _result(call.id)


@pytest.mark.asyncio
async def test_running_execution_is_queried_without_duplicate_start_or_delivery(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id), status="RUNNING")
    genesys = FakeGenesys()
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys)

    first = await reconciler.reconcile_once()
    clock.advance()
    second = await reconciler.reconcile_once()

    assert (first.state, second.state) == ("running", "running")
    assert len(executions.start_calls) == 1
    assert genesys.send_calls == []
    assert (await _outbox(sessions, call.id)).state == "started"


@pytest.mark.asyncio
async def test_bounded_start_failures_move_to_failed_review(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    executions.start_error = GatewayTimeoutError("synthetic start timeout")
    genesys = FakeGenesys()
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys, max_attempts=2)

    first = await reconciler.reconcile_once()
    clock.advance()
    second = await reconciler.reconcile_once()

    assert first.state == "retrying"
    assert second.state == "failed"
    assert len(executions.start_calls) == 2
    row = await _outbox(sessions, call.id)
    assert row.state == "failed"
    assert row.failure_reason == "wrap-up delivery failed; review required"
    async with sessions() as session:
        repository = CallRepository(session)
        stored = await repository.get_wrapup_result(call.id)
        persisted_call = await repository.get(call.id)
    assert stored is not None
    assert stored.disposition == "review_required"
    assert persisted_call is not None
    assert persisted_call.disposition == "review_required"


@pytest.mark.asyncio
async def test_genesys_failure_retries_with_stable_key_after_provider_reread(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    genesys = FakeGenesys()
    genesys.failures = 1
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys)

    first = await reconciler.reconcile_once()
    assert first.state == "retrying"
    assert (await _notification(sessions, call.id)).delivery_state == "pending"
    clock.advance()
    second = await reconciler.reconcile_once()

    assert second.state == "completed"
    assert len(genesys.send_calls) == 2
    assert genesys.send_calls[0][1] == genesys.send_calls[1][1]
    assert len(genesys.get_calls) >= 2
    notification = await _notification(sessions, call.id)
    assert notification.delivery_state == "sent"
    assert notification.provider_reference == "synthetic-genesys-provider-1"


@pytest.mark.asyncio
async def test_genesys_success_before_status_persistence_is_reread_not_resent(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    genesys = FakeGenesys()
    genesys.crash_after_send = True
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys)

    with pytest.raises(CrashSimulation):
        await reconciler.reconcile_once()
    assert (await _notification(sessions, call.id)).delivery_state == "pending"
    genesys.crash_after_send = False
    clock.advance()
    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    assert len(genesys.send_calls) == 1
    assert len(genesys.get_calls) >= 2
    notification = await _notification(sessions, call.id)
    assert notification.delivery_state == "sent"
    assert notification.provider_reference == "synthetic-genesys-provider-1"
    assert notification.delivered_at is not None


@pytest.mark.asyncio
async def test_permanent_delivery_failure_preserves_original_result_and_pending_notification(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    genesys = FakeGenesys()
    genesys.failures = 99
    clock = Clock()
    reconciler = _reconciler(sessions, clock, executions, genesys, max_attempts=2)

    await reconciler.reconcile_once()
    clock.advance()
    outcome = await reconciler.reconcile_once()

    assert outcome.state == "failed"
    row = await _outbox(sessions, call.id)
    assert row.state == "failed"
    assert row.result is not None
    assert row.result["disposition"] == "closed"
    notification = await _notification(sessions, call.id)
    assert notification.delivery_state == "pending"
    async with sessions() as session:
        repository = CallRepository(session)
        assert await repository.get_wrapup_result(call.id) == _result(call.id)
        persisted_call = await repository.get(call.id)
    assert persisted_call is not None
    assert persisted_call.disposition == "review_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disposition", "correlation_key"),
    [
        ("closed", None),
        ("closed", "synthetic-other-key"),
        ("follow_up_required", "matching-key"),
    ],
)
async def test_conflicting_genesys_state_fails_closed_without_another_send(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    disposition: str,
    correlation_key: str | None,
) -> None:
    call = await create_call(sessions)
    await _enqueue(sessions, call)
    executions = FakeExecutions(_result(call.id))
    genesys = FakeGenesys()
    key = f"genesys-disposition:{call.id}"
    genesys.current = GenesysDisposition(
        conversation_id=call.genesys_conversation_id,
        disposition=disposition,
        correlation_key=(
            key if correlation_key == "matching-key" else correlation_key
        ),
        provider_reference="synthetic-existing-provider-reference",
    )
    reconciler = _reconciler(
        sessions, Clock(), executions, genesys, max_attempts=1
    )

    outcome = await reconciler.reconcile_once()

    assert outcome.state == "failed"
    assert genesys.send_calls == []
    assert (await _outbox(sessions, call.id)).state == "failed"
    assert (await _notification(sessions, call.id)).delivery_state == "pending"
    async with sessions() as session:
        repository = CallRepository(session)
        assert await repository.get_wrapup_result(call.id) == _result(call.id)
        persisted_call = await repository.get(call.id)
    assert persisted_call is not None
    assert persisted_call.disposition == "review_required"


@pytest.mark.asyncio
async def test_mistral_execution_gateway_uses_the_documented_client_boundary() -> None:
    call_id = UUID("12345678-1234-5678-1234-567812345678")
    execution_id = f"dda-wrapup-{call_id}"

    class FakeExecutionsResource:
        async def get_workflow_execution_async(self, *, execution_id: str):
            return SimpleNamespace(
                execution_id=execution_id,
                status=SimpleNamespace(value="COMPLETED"),
                result={"call_id": str(call_id), "disposition": "closed"},
            )

    class FakeWorkflows:
        def __init__(self) -> None:
            self.executions = FakeExecutionsResource()
            self.start_calls: list[dict[str, Any]] = []

        async def execute_workflow_async(self, **kwargs: Any):
            self.start_calls.append(kwargs)
            return SimpleNamespace(
                execution_id=kwargs["execution_id"],
                status="RUNNING",
                result=None,
            )

    workflows = FakeWorkflows()
    gateway = MistralWorkflowExecutionGateway(
        client=SimpleNamespace(workflows=workflows)
    )
    started = await gateway.start_execution(
        workflow_identifier="dda_call_wrapup",
        input={"call_id": str(call_id), "transcript": None},
        execution_id=execution_id,
    )
    fetched = await gateway.get_execution(execution_id)

    assert started.status == "RUNNING"
    assert fetched is not None
    assert fetched.status == "COMPLETED"
    assert fetched.result == {"call_id": str(call_id), "disposition": "closed"}
    assert workflows.start_calls == [
        {
            "workflow_identifier": "dda_call_wrapup",
            "input": {"call_id": str(call_id), "transcript": None},
            "execution_id": execution_id,
        }
    ]


@pytest.mark.asyncio
async def test_genesys_adapter_maps_injectable_transport_and_mock_rereads() -> None:
    class FakeTransport:
        def __init__(self) -> None:
            self.send_calls: list[tuple[GenesysDisposition, str]] = []

        async def get_disposition(self, conversation_id: str):
            return {
                "conversation_id": conversation_id,
                "disposition": "closed",
                "correlation_key": "synthetic-key",
                "provider_reference": "synthetic-provider-reference",
            }

        async def send_disposition(
            self, disposition: GenesysDisposition, idempotency_key: str
        ):
            self.send_calls.append((disposition, idempotency_key))
            return {
                "state": "sent",
                "provider_reference": "synthetic-provider-reference",
            }

    transport = FakeTransport()
    adapter = GenesysAdapter("synthetic-secret", transport=transport)
    current = await adapter.get_disposition("synthetic-conversation")
    assert current is not None
    assert current.disposition == "closed"
    assert current.provider_reference == "synthetic-provider-reference"
    delivery = await adapter.send_disposition(current, "synthetic-key")
    assert delivery.channel == "genesys_disposition"
    assert delivery.idempotency_key == "synthetic-key"
    assert delivery.provider_reference == "synthetic-provider-reference"
    assert transport.send_calls == [(current, "synthetic-key")]

    mock = MockGenesysGateway()
    assert await mock.get_disposition("synthetic-conversation") is None
    await mock.send_disposition(current, "synthetic-key")
    reread = await mock.get_disposition("synthetic-conversation")
    assert reread is not None
    assert reread.disposition == "closed"
    assert len(mock.send_calls) == 1
    assert len(mock.get_calls) == 2
