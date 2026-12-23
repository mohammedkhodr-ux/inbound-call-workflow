"""Task 9: signed Mistral intake, atomic deduplication, and durable enqueue."""

import asyncio
import hashlib
import hmac
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from db.models.dda_call_center import CallIdentity, TicketAction, WebhookEvent
from dda_call_center.adapters.base import GatewayTimeoutError
from dda_call_center.db import get_session
from dda_call_center.models import (
    CallCreate,
    ConsentEvidence,
    VerifiedIdentity,
    WrapupInput,
    WrapupResult,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.wrapup import DurableWrapupEnqueuer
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


class FakeEnqueuer:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[WrapupInput] = []

    async def enqueue(self, wrapup: WrapupInput) -> None:
        self.calls.append(wrapup)
        if self.failures:
            self.failures -= 1
            raise GatewayTimeoutError("synthetic workflow enqueue timeout")


def _app(sessions: async_sessionmaker[AsyncSession], enqueuer: FakeEnqueuer):
    # Imported lazily after apps/api/tests/conftest.py disables telemetry.
    from api.dda import create_app

    app = create_app(_settings())

    async def override_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.state.wrapup_enqueuer = enqueuer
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


@pytest.mark.asyncio
async def test_invalid_signature_is_401_and_never_enqueues(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body()

    async with make_client(app) as client:
        response = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": "hmac-sha256=" + "0" * 64}
        )

    assert response.status_code == 401
    assert enqueuer.calls == []
    assert await _webhook_rows(sessions) == []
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
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    original = _body()
    changed = original.replace(b"call_ended", b"call_Ended", 1)

    async with make_client(app) as client:
        response = await client.post(
            WEBHOOK,
            content=changed,
            headers={"x-mistral-signature": _signature(original)},
        )

    assert response.status_code == 401
    assert enqueuer.calls == []


@pytest.mark.asyncio
async def test_valid_call_ended_acknowledges_and_enqueues_only_wrapup(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body()

    async with make_client(app) as client:
        response = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )

    assert response.status_code == 202
    payload = response.json()
    assert payload["status"] == "accepted"
    assert payload["duplicate"] is False
    assert UUID(payload["call_id"]) == call_id
    assert len(enqueuer.calls) == 1
    wrapup = enqueuer.calls[0]
    assert wrapup.call_id == call_id
    assert wrapup.transcript is not None
    assert [(turn.speaker, turn.text) for turn in wrapup.transcript] == [
        ("agent", "Should I close ticket INC0000001?"),
        ("caller", "Yes"),
    ]
    # A fast acknowledgement starts durable work; it does not run wrap-up inline.
    assert payload["disposition"] == "pending"


@pytest.mark.asyncio
async def test_duplicate_call_ended_is_acknowledged_without_repeating_enqueue(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _create_call(sessions)
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body()

    async with make_client(app) as client:
        first = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )
        second = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["duplicate"] is True
    assert len(enqueuer.calls) == 1
    assert len(await _webhook_rows(sessions)) == 1


@pytest.mark.asyncio
async def test_concurrent_duplicates_have_one_dedup_winner_and_one_enqueue(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _create_call(sessions)
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body()

    async with make_client(app) as client:
        responses = await asyncio.gather(
            *[
                client.post(
                    WEBHOOK,
                    content=body,
                    headers={"x-mistral-signature": _signature(body)},
                )
                for _ in range(8)
            ]
        )

    assert [response.status_code for response in responses] == [202] * 8
    assert sum(response.json()["duplicate"] for response in responses) == 7
    assert len(enqueuer.calls) == 1
    assert len(await _webhook_rows(sessions)) == 1


@pytest.mark.asyncio
async def test_enqueue_failure_releases_dedup_so_a_retry_can_start_wrapup(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _create_call(sessions)
    enqueuer = FakeEnqueuer(failures=1)
    app = _app(sessions, enqueuer)
    body = _body()

    async with make_client(app) as client:
        failed = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )
        retry = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )
        duplicate = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )

    assert failed.status_code == 503
    assert retry.status_code == 202
    assert retry.json()["duplicate"] is False
    assert duplicate.status_code == 202
    assert duplicate.json()["duplicate"] is True
    assert len(enqueuer.calls) == 2
    assert len(await _webhook_rows(sessions)) == 1


@pytest.mark.asyncio
async def test_missing_best_effort_transcript_is_passed_as_missing_for_gateway_retrieval(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call_id = await _create_call(sessions)
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body(transcript=None)

    async with make_client(app) as client:
        response = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )

    assert response.status_code == 202
    assert enqueuer.calls[0].call_id == call_id
    assert enqueuer.calls[0].transcript is None


@pytest.mark.asyncio
async def test_unknown_session_is_accepted_for_review_without_enqueue(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body(session_id="unknown-synthetic-session")

    async with make_client(app) as client:
        response = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )

    assert response.status_code == 202
    assert response.json()["disposition"] == "review_required"
    assert response.json()["call_id"] is None
    assert enqueuer.calls == []
    rows = await _webhook_rows(sessions)
    assert len(rows) == 1
    assert rows[0].processing_state == "review_required"


@pytest.mark.asyncio
async def test_signed_malformed_json_is_400_and_not_enqueued(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = b"{not-json"

    async with make_client(app) as client:
        response = await client.post(
            WEBHOOK, content=body, headers={"x-mistral-signature": _signature(body)}
        )

    assert response.status_code == 400
    assert enqueuer.calls == []


@pytest.mark.asyncio
async def test_durable_enqueuer_uses_a_deterministic_execution_id() -> None:
    class FakeWorkflows:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def execute_workflow_async(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    class FakeClient:
        def __init__(self) -> None:
            self.workflows = FakeWorkflows()

    client = FakeClient()
    enqueuer = DurableWrapupEnqueuer(client=client)
    call_id = uuid4()
    wrapup = WrapupInput(call_id=call_id)

    await enqueuer.enqueue(wrapup)

    assert client.workflows.calls == [
        {
            "workflow_identifier": "dda_call_wrapup",
            "input": wrapup.model_dump(mode="json"),
            "execution_id": f"dda-wrapup-{call_id}",
        }
    ]


@pytest.mark.asyncio
async def test_webhook_dedup_record_is_atomic_in_postgres(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """The route tests above exercise the winner; this checks the actual unique row count."""

    await _create_call(sessions)
    enqueuer = FakeEnqueuer()
    app = _app(sessions, enqueuer)
    body = _body()
    async with make_client(app) as client:
        await asyncio.gather(
            *[
                client.post(
                    WEBHOOK,
                    content=body,
                    headers={"x-mistral-signature": _signature(body)},
                )
                for _ in range(4)
            ]
        )
    async with sessions() as session:
        count = await session.scalar(select(func.count()).select_from(WebhookEvent))
    assert count == 1
    assert len(enqueuer.calls) == 1


@pytest.mark.asyncio
async def test_wrapup_result_and_genesys_disposition_round_trip_in_postgres(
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
        action_count = await session.scalar(
            select(func.count()).select_from(TicketAction)
        )

    assert call is not None
    assert call.state == "ended"
    assert call.disposition == "closed"
    assert call.ended_at is not None
    assert stored_identity is not None
    assert stored_identity.subject == identity.subject
    assert stored_result == result
    assert action_count == 1

    async with sessions() as session:
        repository = CallRepository(session)
        duplicate = await repository.complete_wrapup(
            call_id,
            result.model_copy(update={"disposition": "follow_up_required"}),
            None,
        )
        call_after_duplicate = await repository.get(call_id)

    assert duplicate == result
    assert call_after_duplicate is not None
    assert call_after_duplicate.disposition == "closed"
