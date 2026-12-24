"""Secured operator queue, detail, and contact-reveal route tests (plan task 4)."""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from db.models.dda_call_center import (
    CallContextToken,
    CallIdentity,
    CallSession as CallSessionRow,
    Notification,
    OIDCState,
    SurveyResponse as SurveyResponseRow,
    TicketAction,
    WrapupOutbox,
)
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import (
    CallCreate,
    CallSummary,
    ConsentEvidence,
    Ticket,
    WrapupResult,
)
from dda_call_center.operator.repository import OperatorRepository
from dda_call_center.repositories import CallRepository
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import SYNTHETIC_GENESYS_SECRET
from support.dda import database_url as database_url
from support.dda import make_client, make_settings
from support.dda import sessions as sessions
from support.operator import (
    build_operator_app,
    operator_csrf_headers,
    sign_in_operator,
)

CALLS_PATH = "/api/operator/calls"


@dataclass(frozen=True)
class _ApiCall:
    call_id: uuid.UUID
    ticket_id: str
    mistral_session_id: str


async def _seed_call(
    sessions: async_sessionmaker[AsyncSession],
    *,
    language: str = "en",
    disposition: str = "closed",
    outbox_state: str = "completed",
    delivery_state: str = "sent",
    with_outbox: bool = True,
) -> _ApiCall:
    mistral_session_id = f"synthetic-call-session-{uuid.uuid4().hex}"
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-genesys-{uuid.uuid4().hex}",
                mistral_session_id=mistral_session_id,
                language=language,
                state="ended",
                disposition=disposition,
            )
        )
        call_id = call.id
        ticket_id = f"INC-{call_id.hex[:10]}"
        now = datetime.now(UTC)
        evidence = ConsentEvidence(
            ticket_id=ticket_id,
            question="Synthetic consent question",
            answer="Yes",
            turn_index=0,
        )
        wrapup = WrapupResult(
            call_id=call_id,
            disposition=disposition,
            ticket_action="close",
            ticket_id=ticket_id,
            summary=CallSummary(
                language=language,
                summary="caller: Synthetic grounded quote",
                disposition=disposition,
                ticket_id=ticket_id,
            ),
            consent_evidence=evidence,
        )
        session.add(
            CallIdentity(
                call_id=call_id,
                subject=f"synthetic-subject-{call_id.hex}",
                full_name="Synthetic Caller",
                email="synthetic.caller@example.invalid",
                phone_number="+971500000000",
                authenticated_at=now,
            )
        )
        session.add_all(
            [
                OIDCState(
                    call_id=call_id,
                    state_hash=uuid.uuid4().hex,
                    nonce=f"synthetic-nonce-{call_id.hex}",
                    code_verifier=f"synthetic-pkce-{call_id.hex}-0123456789",
                    redirect_uri="https://synthetic.invalid/oidc/callback",
                    expires_at=now + timedelta(hours=1),
                ),
                CallContextToken(
                    token_hash=uuid.uuid4().hex,
                    call_id=call_id,
                    expires_at=now + timedelta(hours=1),
                ),
                CallSessionRow(
                    session_id_hash=uuid.uuid4().hex,
                    call_id=call_id,
                    expires_at=now + timedelta(hours=1),
                    allowed_actions=[],
                ),
            ]
        )
        if with_outbox:
            session.add(
                WrapupOutbox(
                    call_id=call_id,
                    session_id=f"synthetic-outbox-session-{call_id.hex}",
                    event="call_ended",
                    payload_hash=f"synthetic-webhook-secret-{call_id.hex}",
                    execution_id=f"synthetic-execution-{call_id.hex}",
                    state=outbox_state,
                    attempts=0,
                    result=wrapup.model_dump(mode="json"),
                    completed_at=now if outbox_state == "completed" else None,
                )
            )
        session.add(
            TicketAction(
                call_id=call_id,
                ticket_id=ticket_id,
                action_type="wrapup",
                idempotency_key=f"wrapup:{call_id}",
                status="completed",
                result=wrapup.model_dump(mode="json"),
                consent_evidence=evidence.model_dump(mode="json"),
                attempts=0,
                created_at=now,
                updated_at=now,
                completed_at=now,
            )
        )
        session.add(
            Notification(
                call_id=call_id,
                channel="genesys_disposition",
                template_version="wrapup-v1",
                idempotency_key=f"synthetic-delivery-{call_id.hex}",
                delivery_state=delivery_state,
                provider_reference="synthetic-provider-reference",
                created_at=now,
                updated_at=now,
                delivered_at=now if delivery_state == "sent" else None,
            )
        )
        session.add(
            SurveyResponseRow(
                call_id=call_id,
                rating=4,
                comment="Synthetic survey comment",
                submitted_at=now,
            )
        )
        await session.commit()
    return _ApiCall(
        call_id=call_id,
        ticket_id=ticket_id,
        mistral_session_id=mistral_session_id,
    )


def _gateway(*calls: _ApiCall) -> MockServiceNowGateway:
    return MockServiceNowGateway(
        [
            Ticket(
                ticket_id=call.ticket_id,
                subject="Synthetic password reset",
                description="Synthetic provider description must not be exposed",
                state="closed",
                sentiment="negative",
                work_notes="Synthetic baseline work note",
            )
            for call in calls
        ]
    )


def _app(
    sessions: async_sessionmaker[AsyncSession], gateway: MockServiceNowGateway
) -> FastAPI:
    return build_operator_app(
        make_settings(operator_demo_enabled=True), sessions, gateway
    )


def _json_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {
            key for nested in value.values() for key in _json_keys(nested)
        }
    if isinstance(value, list):
        return {key for nested in value for key in _json_keys(nested)}
    return set()


@pytest.mark.asyncio
async def test_initial_call_payloads_exclude_contact_and_voice_secrets(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = await _seed_call(sessions)
    app = _app(sessions, _gateway(seeded))
    async with make_client(app) as client:
        await sign_in_operator(client)
        queue = await client.get(CALLS_PATH)
        detail = await client.get(f"{CALLS_PATH}/{seeded.call_id}")

    assert queue.status_code == 200, queue.text
    assert detail.status_code == 200, detail.text
    forbidden_keys = {
        "full_name",
        "email",
        "phone_number",
        "description",
        "genesys_conversation_id",
        "mistral_session_id",
        "session_id",
        "session_id_hash",
        "idempotency_key",
        "provider_reference",
        "state_hash",
        "nonce",
        "code_verifier",
        "token_hash",
        "context_token",
        "webhook_secret",
        "provider_credentials",
    }
    for response in (queue, detail):
        payload = response.json()
        assert not (_json_keys(payload) & forbidden_keys)
        serialized = json.dumps(payload)
        for forbidden in (
            "Synthetic Caller",
            "synthetic.caller@example.invalid",
            "+971500000000",
            f"synthetic-subject-{seeded.call_id.hex}",
            seeded.mistral_session_id,
            f"synthetic-outbox-session-{seeded.call_id.hex}",
            f"synthetic-nonce-{seeded.call_id.hex}",
            f"synthetic-pkce-{seeded.call_id.hex}",
            f"synthetic-webhook-secret-{seeded.call_id.hex}",
            "Synthetic provider description must not be exposed",
            "synthetic-provider-reference",
            "synthetic-delivery-",
            SYNTHETIC_GENESYS_SECRET,
        ):
            assert forbidden not in serialized


@pytest.mark.asyncio
async def test_queue_filters_and_detail_not_found(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    opened = await _seed_call(sessions)
    required = await _seed_call(sessions, delivery_state="failed")
    arabic = await _seed_call(
        sessions, language="ar", disposition="review_required"
    )
    without_outbox = await _seed_call(sessions, with_outbox=False)
    app = _app(sessions, _gateway(opened, required, arabic, without_outbox))
    async with make_client(app) as client:
        await sign_in_operator(client)
        required_response = await client.get(CALLS_PATH, params={"review": "required"})
        open_response = await client.get(CALLS_PATH, params={"review": "open"})
        filtered = await client.get(
            CALLS_PATH,
            params={"language": "ar", "disposition": "review_required"},
        )
        limited = await client.get(CALLS_PATH, params={"limit": 1})
        invalid_low = await client.get(CALLS_PATH, params={"limit": 0})
        invalid_high = await client.get(CALLS_PATH, params={"limit": 51})
        missing_id = uuid.uuid4()
        missing = await client.get(f"{CALLS_PATH}/{missing_id}")
        not_queued = await client.get(f"{CALLS_PATH}/{without_outbox.call_id}")

    assert required_response.status_code == 200
    assert [row["call_id"] for row in required_response.json()] == [
        str(required.call_id)
    ]
    assert open_response.status_code == 200
    assert {row["call_id"] for row in open_response.json()} == {
        str(opened.call_id),
        str(arabic.call_id),
    }
    assert [row["call_id"] for row in filtered.json()] == [str(arabic.call_id)]
    assert len(limited.json()) == 1
    assert invalid_low.status_code == 422
    assert invalid_high.status_code == 422
    assert missing.status_code == 404
    assert str(missing_id) not in missing.text
    assert not_queued.status_code == 404
    assert str(without_outbox.call_id) not in not_queued.text


@pytest.mark.asyncio
async def test_contact_reveal_requires_csrf_and_appends_value_free_audit(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = await _seed_call(sessions)
    app = _app(sessions, _gateway(seeded))
    path = f"{CALLS_PATH}/{seeded.call_id}/contact-reveal"
    async with make_client(app) as client:
        await sign_in_operator(client)
        missing_csrf = await client.post(path)
        wrong_csrf = await client.post(path, headers={"x-operator-csrf": "wrong"})
        async with sessions() as session:
            assert await OperatorRepository(session).list_audit_events(seeded.call_id) == []

        revealed = await client.post(path, headers=operator_csrf_headers(client))
        detail_after = await client.get(f"{CALLS_PATH}/{seeded.call_id}")

    assert missing_csrf.status_code == 403
    assert wrong_csrf.status_code == 403
    assert revealed.status_code == 200, revealed.text
    assert revealed.json() == {
        "full_name": "Synthetic Caller",
        "email": "synthetic.caller@example.invalid",
        "phone_number": "+971500000000",
    }
    assert detail_after.status_code == 200
    assert not (_json_keys(detail_after.json()) & {"full_name", "email", "phone_number"})

    async with sessions() as session:
        events = await OperatorRepository(session).list_audit_events(seeded.call_id)
    assert len(events) == 1
    event = events[0]
    assert event.action == "contact_reveal"
    assert event.status == "completed"
    assert event.operator_id == "synthetic-operator"
    assert event.call_id == seeded.call_id
    serialized = json.dumps(event.model_dump(mode="json"))
    for value in revealed.json().values():
        assert value not in serialized
    assert f"synthetic-subject-{seeded.call_id.hex}" not in serialized


@pytest.mark.asyncio
async def test_call_routes_require_an_operator_session(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = await _seed_call(sessions)
    app = _app(sessions, _gateway(seeded))
    async with make_client(app) as client:
        queue = await client.get(CALLS_PATH)
        detail = await client.get(f"{CALLS_PATH}/{seeded.call_id}")

    assert queue.status_code == 401
    assert detail.status_code == 401
    assert str(seeded.call_id) not in queue.text
    assert str(seeded.call_id) not in detail.text


def test_operator_call_routes_have_documentation_and_secured_inheritance() -> None:
    from mistralai_capabilities.fastapi.routing import anonymous_paths

    app = _app(
        async_sessionmaker(),
        MockServiceNowGateway(),
    )
    paths = app.openapi()["paths"]
    expected = {
        CALLS_PATH: {"get"},
        f"{CALLS_PATH}/{{call_id}}": {"get"},
        f"{CALLS_PATH}/{{call_id}}/contact-reveal": {"post"},
    }
    anonymous = anonymous_paths("api.routers")
    for path, methods in expected.items():
        assert path in paths
        assert path not in anonymous
        for method in methods:
            operation = paths[path][method]
            assert operation["summary"]
            assert operation["description"]
