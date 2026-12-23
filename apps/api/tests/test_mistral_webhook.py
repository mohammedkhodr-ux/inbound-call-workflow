"""Task 9: signed Mistral intake and atomic webhook/outbox persistence."""

import asyncio
import hashlib
import hmac
import json
from uuid import UUID, uuid4

import pytest
from db.models.dda_call_center import (
    CallIdentity,
    Notification,
    TicketAction,
    WebhookEvent,
    WrapupOutbox,
)
from dda_call_center.db import get_session
from dda_call_center.models import (
    CallCreate,
    ConsentEvidence,
    VerifiedIdentity,
    WrapupResult,
)
from dda_call_center.repositories import CallRepository
from env.dda_call_center import Settings
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    database_url as database_url,
    make_client,
    make_settings,
    sessions as sessions,
)

WEBHOOK = "/webhooks/mistral"
SECRET = "synthetic-mistral-webhook-secret-0123456789"
SESSION_ID = "6f1c2b9e-3d4a-4f5b-8c7d-9e0a1b2c3d4e"
_UNSET = object()


def _settings() -> Settings:
    return make_settings(mistral_webhook_secret=SECRET)


def _signature(raw_body: bytes, secret: str = SECRET) -> str:
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return f"hmac-sha256={digest}"


def _body(*, session_id: str = SESSION_ID, transcript: object = _UNSET) -> bytes:
    if transcript is _UNSET:
        transcript = [
            {"role": "assistant", "content": "Should I close ticket INC0000001?"},
            {"role": "user", "content": "Yes"},
        ]
    return json.dumps(
        {
            "event": "call_ended",
            "created_at": "2026-12-22T12:00:00Z",
            "data": {
                "session_id": session_id,
                "agent_id": "synthetic-agent",
                "transcript": transcript,
            },
        }
    ).encode()


def _app(sessions: async_sessionmaker[AsyncSession]):
    # Imported lazily after apps/api/tests/conftest.py disables telemetry.
    from api.dda import create_app

    app = create_app(_settings())

    async def override_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    return app


async def _create_call(
    sessions: async_sessionmaker[AsyncSession], session_id: str = SESSION_ID
) -> UUID:
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-{uuid4().hex}",
                mistral_session_id=session_id,
                language="en",
                state="ended",
            )
        )
        return call.id


async def _webhook_rows(
    sessions: async_sessionmaker[AsyncSession], event: str = "call_ended"
) -> list[WebhookEvent]:
    async with sessions() as session:
        result = await session.scalars(
            select(WebhookEvent).where(WebhookEvent.event == event)
        )
        return list(result)


async def _outbox_rows(
    sessions: async_sessionmaker[AsyncSession],
) -> list[WrapupOutbox]:
    async with sessions() as session:
        return list(await session.scalars(select(WrapupOutbox)))


async def _post(client, body: bytes, *, signature: str | None = None):
    return await client.post(
        WEBHOOK,
        content=body,
        headers={"x-mistral-signature": signature or _signature(body)},
    )


@pytest.mark.asyncio
async def test_invalid_signature_is_401_and_never_writes_outbox(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await _post(client, _body(), signature="hmac-sha256=" + "0" * 64)

    assert response.status_code == 401
    assert await _webhook_rows(sessions) == []
    assert await _outbox_rows(sessions) == []
    rejected = await _webhook_rows(sessions, "invalid_signature")
    assert len(rejected) == 1
    assert rejected[0].processing_state == "rejected"
    async with sessions() as session:
        assert (await CallRepository(session).get(call_id)) is not None


@pytest.mark.asyncio
async def test_raw_body_hmac_rejects_a_one_byte_change(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _create_call(sessions)
    app = _app(sessions)
    original = _body()
    changed = original.replace(b"call_ended", b"call_Ended", 1)

    async with make_client(app) as client:
        response = await _post(client, changed, signature=_signature(original))

    assert response.status_code == 401
    assert await _outbox_rows(sessions) == []


@pytest.mark.asyncio
async def test_valid_call_ended_acknowledges_and_atomically_writes_outbox(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    app = _app(sessions)
    body = _body()

    async with make_client(app) as client:
        response = await _post(client, body)

    assert response.status_code == 202
    payload = response.json()
    assert payload["status"] == "accepted"
    assert payload["duplicate"] is False
    assert UUID(payload["call_id"]) == call_id
    assert payload["disposition"] == "pending"
    webhooks = await _webhook_rows(sessions)
    outbox = await _outbox_rows(sessions)
    assert len(webhooks) == len(outbox) == 1
    assert webhooks[0].payload_hash == hashlib.sha256(body).hexdigest()
    assert outbox[0].call_id == call_id
    assert outbox[0].session_id == SESSION_ID
    assert outbox[0].event == "call_ended"
    assert outbox[0].payload_hash == webhooks[0].payload_hash
    assert outbox[0].execution_id == f"dda-wrapup-{call_id}"
    assert outbox[0].state == "pending"
    assert outbox[0].result is None
    async with sessions() as session:
        # Acknowledgement does not execute wrap-up or ticket side effects inline.
        assert await CallRepository(session).get_wrapup_result(call_id) is None
        assert await session.scalar(select(func.count()).select_from(TicketAction)) == 0


@pytest.mark.asyncio
async def test_duplicate_call_ended_is_acknowledged_without_repeating_outbox(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _create_call(sessions)
    app = _app(sessions)
    body = _body()

    async with make_client(app) as client:
        first = await _post(client, body)
        second = await _post(client, body)

    assert first.status_code == second.status_code == 202
    assert second.json()["duplicate"] is True
    assert len(await _webhook_rows(sessions)) == 1
    assert len(await _outbox_rows(sessions)) == 1


@pytest.mark.asyncio
async def test_concurrent_duplicates_have_one_dedup_winner_and_one_outbox_row(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _create_call(sessions)
    app = _app(sessions)
    body = _body()

    async with make_client(app) as client:
        responses = await asyncio.gather(*[_post(client, body) for _ in range(8)])

    assert [response.status_code for response in responses] == [202] * 8
    assert sum(response.json()["duplicate"] for response in responses) == 7
    assert len(await _webhook_rows(sessions)) == 1
    assert len(await _outbox_rows(sessions)) == 1


@pytest.mark.asyncio
async def test_missing_best_effort_transcript_is_accepted_for_gateway_retrieval(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await _post(client, _body(transcript=None))

    assert response.status_code == 202
    outbox = await _outbox_rows(sessions)
    assert len(outbox) == 1
    assert outbox[0].call_id == call_id
    # The durable workflow input contains only call_id; the worker retrieves the transcript.
    assert outbox[0].result is None


@pytest.mark.asyncio
async def test_unknown_session_is_accepted_for_review_without_outbox(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    app = _app(sessions)

    async with make_client(app) as client:
        response = await _post(client, _body(session_id="unknown-synthetic-session"))

    assert response.status_code == 202
    assert response.json()["disposition"] == "review_required"
    assert response.json()["call_id"] is None
    assert await _outbox_rows(sessions) == []
    rows = await _webhook_rows(sessions)
    assert len(rows) == 1
    assert rows[0].processing_state == "review_required"


@pytest.mark.asyncio
async def test_signed_malformed_json_is_400_and_not_enqueued(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    app = _app(sessions)
    body = b"{not-json"

    async with make_client(app) as client:
        response = await _post(client, body)

    assert response.status_code == 400
    assert await _webhook_rows(sessions) == []
    assert await _outbox_rows(sessions) == []


@pytest.mark.asyncio
async def test_wrapup_result_and_pending_genesys_disposition_round_trip_in_postgres(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    identity = VerifiedIdentity(subject="synthetic-uaepass-subject")
    evidence = ConsentEvidence(
        ticket_id="INC0000001",
        question="Should I close ticket INC0000001?",
        answer="Yes",
        turn_index=1,
    )
    result = WrapupResult(
        call_id=call_id,
        disposition="closed",
        ticket_action="close",
        ticket_id="INC0000001",
        consent_evidence=evidence,
    )
    async with sessions() as session:
        session.add(CallIdentity(call_id=call_id, subject=identity.subject))
        await session.commit()
        persisted = await CallRepository(session).complete_wrapup(
            call_id, result, evidence
        )

    assert persisted == result
    async with sessions() as session:
        repository = CallRepository(session)
        call = await repository.get(call_id)
        stored_identity = await repository.get_identity(call_id)
        stored_result = await repository.get_wrapup_result(call_id)
        notification = await repository.get_genesys_notification(call_id)
        action_count = await session.scalar(select(func.count()).select_from(TicketAction))
        notification_count = await session.scalar(
            select(func.count()).select_from(Notification)
        )

    assert call is not None
    assert call.state == "ended"
    assert call.disposition == "closed"
    assert call.ended_at is not None
    assert stored_identity is not None
    assert stored_identity.subject == identity.subject
    assert stored_result == result
    assert action_count == notification_count == 1
    assert notification is not None
    assert notification.channel == "genesys_disposition"
    assert notification.idempotency_key == f"genesys-disposition:{call_id}"
    assert notification.delivery_state == "pending"
    assert notification.provider_reference is None
    assert notification.delivered_at is None

    async with sessions() as session:
        repository = CallRepository(session)
        duplicate = await repository.complete_wrapup(
            call_id,
            result.model_copy(update={"disposition": "follow_up_required"}),
            None,
        )
        call_after_duplicate = await repository.get(call_id)
        notification_count = await session.scalar(
            select(func.count()).select_from(Notification)
        )

    assert duplicate == result
    assert call_after_duplicate is not None
    assert call_after_duplicate.disposition == "closed"
    assert notification_count == 1
