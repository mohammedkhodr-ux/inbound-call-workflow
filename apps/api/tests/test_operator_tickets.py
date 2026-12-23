"""Secured operator work-note and escalation routes (plan task 5).

The tests exercise the real file-router tree, Task 3 session/CSRF inheritance, disposable
loopback Postgres, and the synthetic ServiceNow gateway. There is deliberately no close route.
"""

import uuid

import pytest
from db.models.dda_call_center import TicketAction
from db.models.operator_audit_event import OperatorAuditEvent as OperatorAuditEventRow
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import CallCreate, Ticket
from dda_call_center.operator.repository import OperatorActionRepository
from dda_call_center.repositories import CallRepository
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import database_url as database_url
from support.dda import make_client, make_settings
from support.dda import sessions as sessions
from support.operator import (
    build_operator_app,
    operator_csrf_headers,
    sign_in_operator,
)

TICKETS_PATH = "/api/operator/tickets"
TICKET_ID = "INC-OPERATOR-API-1"
BASELINE_NOTES = "Synthetic baseline work note"


def _ticket() -> Ticket:
    return Ticket(
        ticket_id=TICKET_ID,
        subject="Synthetic API ticket",
        description="Synthetic provider description",
        state="open",
        work_notes=BASELINE_NOTES,
    )


async def _seed_call(sessions: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-operator-api-{uuid.uuid4().hex}",
                mistral_session_id=f"synthetic-operator-session-{uuid.uuid4().hex}",
                language="en",
                state="ended",
            )
        )
        return call.id


def _app(
    sessions: async_sessionmaker[AsyncSession], gateway: MockServiceNowGateway
) -> FastAPI:
    return build_operator_app(
        make_settings(operator_demo_enabled=True), sessions, gateway
    )


def _action_headers(client: object, key: str) -> dict[str, str]:
    headers = operator_csrf_headers(client)  # type: ignore[arg-type]
    headers["Idempotency-Key"] = key
    return headers


@pytest.mark.asyncio
async def test_work_note_route_commits_audited_idempotent_action(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call_id = await _seed_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    app = _app(sessions, gateway)
    path = f"{TICKETS_PATH}/{TICKET_ID}/work-notes"
    payload = {
        "call_id": str(call_id),
        "note": "  Synthetic API note  ",
        "reason": "  Synthetic API reason  ",
    }
    async with make_client(app) as client:
        await sign_in_operator(client)
        first = await client.post(
            path, json=payload, headers=_action_headers(client, "api-note")
        )
        repeated = await client.post(
            path, json=payload, headers=_action_headers(client, "api-note")
        )

    assert first.status_code == 200, first.text
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == first.json()
    body = first.json()
    assert set(body) == {"idempotency_key", "action", "status", "ticket"}
    assert body["idempotency_key"] == "operator:work-note:api-note"
    assert body["action"] == "work_note"
    assert body["status"] == "completed"
    notes = body["ticket"]["work_notes"]
    assert notes.count("[dda-operator:operator:work-note:api-note]") == 1
    assert "Synthetic API note" in notes
    assert BASELINE_NOTES in notes
    assert len(gateway.update_calls) == 1

    async with sessions() as session:
        action = await OperatorActionRepository(session).get_action(
            "operator:work-note:api-note"
        )
    assert action is not None
    assert action.intent.status == "completed"
    assert action.audit.status == "completed"
    assert action.intent.reason == "Synthetic API reason"
    assert action.audit.reason == "Synthetic API reason"
    assert action.audit.operator_id == "synthetic-operator"
    assert action.audit.call_id == call_id
    assert action.audit.ticket_id == TICKET_ID


@pytest.mark.asyncio
async def test_escalation_route_preserves_baseline_and_never_closes(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call_id = await _seed_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    app = _app(sessions, gateway)
    async with make_client(app) as client:
        await sign_in_operator(client)
        response = await client.post(
            f"{TICKETS_PATH}/{TICKET_ID}/escalations",
            json={"call_id": str(call_id), "reason": "Synthetic escalation reason"},
            headers=_action_headers(client, "api-escalation"),
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["idempotency_key"] == "operator:escalation:api-escalation"
    assert body["action"] == "escalation"
    assert body["status"] == "completed"
    assert body["ticket"]["state"] == "open"
    assert BASELINE_NOTES in body["ticket"]["work_notes"]
    assert len(gateway.escalate_calls) == 1
    assert gateway.close_calls == []


@pytest.mark.asyncio
async def test_ticket_mutations_require_session_csrf_key_and_strict_inputs(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call_id = await _seed_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    app = _app(sessions, gateway)
    path = f"{TICKETS_PATH}/{TICKET_ID}/work-notes"
    valid = {
        "call_id": str(call_id),
        "note": "Synthetic note",
        "reason": "Synthetic reason",
    }
    async with make_client(app) as client:
        unauthenticated = await client.post(
            path, json=valid, headers={"Idempotency-Key": "unauthenticated"}
        )
        await sign_in_operator(client)
        missing_csrf = await client.post(
            path, json=valid, headers={"Idempotency-Key": "missing-csrf"}
        )
        missing_key = await client.post(
            path, json=valid, headers=operator_csrf_headers(client)
        )
        blank_note = await client.post(
            path,
            json={**valid, "note": "   "},
            headers=_action_headers(client, "blank-note"),
        )
        blank_reason = await client.post(
            path,
            json={**valid, "reason": "\n"},
            headers=_action_headers(client, "blank-reason"),
        )
        extra = await client.post(
            path,
            json={**valid, "state": "closed"},
            headers=_action_headers(client, "extra"),
        )
        blank_key = await client.post(
            path, json=valid, headers=_action_headers(client, "   ")
        )
        long_key = await client.post(
            path, json=valid, headers=_action_headers(client, "x" * 256)
        )
        escalation_extra = await client.post(
            f"{TICKETS_PATH}/{TICKET_ID}/escalations",
            json={"call_id": str(call_id), "reason": "Reason", "note": "forbidden"},
            headers=_action_headers(client, "escalation-extra"),
        )

    assert unauthenticated.status_code == 401
    assert missing_csrf.status_code == 403
    assert missing_key.status_code == 422
    assert blank_note.status_code == 422
    assert blank_reason.status_code == 422
    assert extra.status_code == 422
    assert blank_key.status_code == 422
    assert long_key.status_code == 422
    assert escalation_extra.status_code == 422
    assert gateway.update_calls == []
    assert gateway.escalate_calls == []
    assert gateway.close_calls == []
    async with sessions() as session:
        intents = (await session.execute(select(TicketAction))).scalars().all()
        audits = (
            (await session.execute(select(OperatorAuditEventRow))).scalars().all()
        )
    assert intents == []
    assert audits == []


@pytest.mark.asyncio
async def test_no_operator_close_ticket_route(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call_id = await _seed_call(sessions)
    gateway = MockServiceNowGateway([_ticket()])
    app = _app(sessions, gateway)
    async with make_client(app) as client:
        await sign_in_operator(client)
        response = await client.post(
            f"{TICKETS_PATH}/{TICKET_ID}/close",
            json={"call_id": str(call_id), "reason": "Must not close"},
            headers=_action_headers(client, "close-attempt"),
        )

    assert response.status_code == 404
    assert gateway.close_calls == []
    assert gateway.update_calls == []
    assert gateway.escalate_calls == []


def test_operator_ticket_routes_have_documentation_and_secured_inheritance() -> None:
    from mistralai_capabilities.fastapi.routing import anonymous_paths

    app = _app(async_sessionmaker(), MockServiceNowGateway())
    paths = app.openapi()["paths"]
    expected = {
        f"{TICKETS_PATH}/{{ticket_id}}/work-notes",
        f"{TICKETS_PATH}/{{ticket_id}}/escalations",
    }
    anonymous = anonymous_paths("api.routers")
    for path in expected:
        assert path in paths
        assert path not in anonymous
        operation = paths[path]["post"]
        assert operation["summary"]
        assert operation["description"]
        parameters = operation["parameters"]
        assert any(
            parameter["name"] == "Idempotency-Key"
            and parameter["in"] == "header"
            and parameter["required"] is True
            for parameter in parameters
        )
    result_schema = app.openapi()["components"]["schemas"]["OperatorActionResult"]
    assert set(result_schema["required"]) == {
        "idempotency_key",
        "action",
        "status",
        "ticket",
    }
    assert not any(
        path.startswith("/api/operator") and "close" in path.casefold()
        for path in paths
    )
