"""Transactional outbox, lease, and stale-claim recovery tests (Task 9 recovery)."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from db.models.dda_call_center import Call, WebhookEvent, WrapupOutbox
from dda_call_center.models import WebhookEventCreate, WrapupResult
from dda_call_center.services.outbox import StaleClaimError, WrapupOutboxRepository
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pg_support import create_call, database_url as database_url, sessions as sessions

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _event(session_id: str) -> WebhookEventCreate:
    return WebhookEventCreate(
        provider="mistral",
        event="call_ended",
        session_id=session_id,
        payload_hash=hashlib.sha256(b"synthetic-call-ended").hexdigest(),
    )


async def _outbox(sessions: async_sessionmaker[AsyncSession], call_id):
    async with sessions() as session:
        return await session.scalar(select(WrapupOutbox).where(WrapupOutbox.call_id == call_id))


async def _counts(sessions: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    async with sessions() as session:
        webhooks = await session.scalar(select(func.count()).select_from(WebhookEvent))
        outbox = await session.scalar(select(func.count()).select_from(WrapupOutbox))
    return int(webhooks or 0), int(outbox or 0)


@pytest.mark.asyncio
async def test_enqueue_webhook_commits_dedup_and_outbox_atomically(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    event = _event(call.mistral_session_id or "")
    async with sessions() as session:
        repository = WrapupOutboxRepository(session)
        first = await repository.enqueue_webhook(event, call.id)
        second = await repository.enqueue_webhook(event, call.id)

    assert (first, second) == (True, False)
    assert await _counts(sessions) == (1, 1)
    row = await _outbox(sessions, call.id)
    assert row is not None
    assert row.state == "pending"
    assert row.execution_id == f"dda-wrapup-{call.id}"
    assert row.session_id == event.session_id
    assert row.payload_hash == event.payload_hash


@pytest.mark.asyncio
async def test_outbox_failure_rolls_back_the_webhook_dedup_record(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    event = _event(call.mistral_session_id or "")
    async with sessions() as session:
        with pytest.raises(SQLAlchemyError):
            await WrapupOutboxRepository(session).enqueue_webhook(event, uuid4())

    assert await _counts(sessions) == (0, 0)


@pytest.mark.asyncio
async def test_concurrent_enqueue_has_one_transaction_winner(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    event = _event(call.mistral_session_id or "")

    async def enqueue() -> bool:
        async with sessions() as session:
            return await WrapupOutboxRepository(session).enqueue_webhook(event, call.id)

    results = await asyncio.gather(*(enqueue() for _ in range(8)))

    assert results.count(True) == 1
    assert results.count(False) == 7
    assert await _counts(sessions) == (1, 1)


@pytest.mark.asyncio
async def test_lease_expiry_recovers_and_stale_claim_cannot_finish(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    event = _event(call.mistral_session_id or "")
    async with sessions() as session:
        await WrapupOutboxRepository(session).enqueue_webhook(event, call.id)

    async with sessions() as session:
        repository = WrapupOutboxRepository(session, lease_duration=timedelta(seconds=30))
        first = await repository.claim_next(NOW)
        concurrent = await repository.claim_next(NOW)
    assert first is not None
    assert concurrent is None
    assert first.attempts == 1

    second_claim_time = NOW + timedelta(seconds=31)
    async with sessions() as session:
        repository = WrapupOutboxRepository(session, lease_duration=timedelta(seconds=30))
        assert await repository.claim_next(NOW + timedelta(seconds=29)) is None
        second = await repository.claim_next(second_claim_time)
    assert second is not None
    assert second.attempts == 2
    assert second.lease_token != first.lease_token

    async with sessions() as session:
        repository = WrapupOutboxRepository(session, clock=lambda: second_claim_time)
        with pytest.raises(StaleClaimError):
            await repository.mark_started(first, first.execution_id)
        with pytest.raises(StaleClaimError):
            await repository.release(first, retryable=True)
        await repository.mark_started(second, second.execution_id)
        await repository.save_result(
            second,
            WrapupResult(call_id=call.id, disposition="completed"),
        )
        await repository.complete(second)

    row = await _outbox(sessions, call.id)
    assert row is not None
    assert row.state == "completed"
    assert row.lease_token_hash is None
    assert row.completed_at is not None


@pytest.mark.asyncio
async def test_bounded_retry_moves_to_value_free_failed_review_without_losing_result(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    event = _event(call.mistral_session_id or "")
    async with sessions() as session:
        await WrapupOutboxRepository(session, max_attempts=2).enqueue_webhook(event, call.id)

    result = WrapupResult(
        call_id=call.id,
        disposition="closed",
        ticket_action="close",
        ticket_id="INC0000001",
        reason="synthetic-result-that-must-survive",
    )
    for attempt in range(2):
        claim_time = NOW + timedelta(minutes=attempt * 5)
        async with sessions() as session:
            repository = WrapupOutboxRepository(session, max_attempts=2, clock=lambda: claim_time)
            claim = await repository.claim_next(claim_time)
            assert claim is not None
            await repository.mark_started(claim, claim.execution_id)
            await repository.save_result(claim, result)
            await repository.release(claim, retryable=True)

    row = await _outbox(sessions, call.id)
    assert row is not None
    assert row.state == "failed"
    assert row.attempts == 2
    assert row.result is not None
    assert row.result["reason"] == "synthetic-result-that-must-survive"
    assert row.failure_reason == "wrap-up delivery failed; review required"
    assert call.genesys_conversation_id not in row.failure_reason
    async with sessions() as session:
        persisted_call = await session.get(Call, call.id)
    assert persisted_call is not None
    assert persisted_call.disposition == "review_required"
