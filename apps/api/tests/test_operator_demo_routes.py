"""ASGI end-to-end tests of the synthetic operator demo (plan task 10).

The flow drives the real route tree against a disposable loopback Postgres database seeded by
``seed_operator_demo`` and the injectable in-memory ServiceNow mock: sign-in, queue, detail,
contact reveal, work note, escalation, a repeated action key, and sign-out. Every identity,
contact value, ticket, and credential is fixed and synthetic; no real provider is contacted.

The basename differs from the package suite's ``test_operator_demo.py`` on purpose: pytest's
prepend import mode cannot collect two same-basename modules from different directories.
"""

import pytest
from db.models.operator_audit_event import OperatorAuditEvent as OperatorAuditEventRow
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.operator.demo import (
    DEMO_CALL_IDS,
    demo_servicenow_gateway,
    seed_operator_demo,
)
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import database_url as database_url
from support.dda import make_client, make_settings
from support.dda import sessions as sessions
from support.operator import (
    OPERATOR_ORIGIN,
    build_operator_app,
    operator_csrf_headers,
    sign_in_operator,
)

SESSION_PATH = "/api/operator/session"
CALLS_PATH = "/api/operator/calls"
TICKETS_PATH = "/api/operator/tickets"
TICKET_ID = "INC-DEMO-0001"
BASELINE_NOTES = "Synthetic baseline work note one"
PROVIDER_DESCRIPTION = "Synthetic provider description for demo ticket one"

_EN_CALL_ID = DEMO_CALL_IDS[0]
_AR_CALL_ID = DEMO_CALL_IDS[1]

# Every revealed value the privacy assertions below forbid in initial payloads and audit rows.
REVEALED_VALUES = (
    "Synthetic Demo Caller One",
    "synthetic.demo.caller.one@example.invalid",
    "+971500000001",
    "عميلة تجريبية اصطناعية",
    "synthetic.demo.caller.two@example.invalid",
    "+971500000002",
    "Synthetic Demo Caller Three",
    "synthetic.demo.caller.three@example.invalid",
    "+971500000003",
)
IDENTITY_SUBJECTS = (
    "synthetic-demo-subject-0001",
    "synthetic-demo-subject-0002",
    "synthetic-demo-subject-0003",
)


async def _seeded_app(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[FastAPI, MockServiceNowGateway]:
    gateway = demo_servicenow_gateway()
    async with sessions() as session:
        result = await seed_operator_demo(session, gateway)
    assert result.created is True
    assert result.call_ids == list(DEMO_CALL_IDS)
    app = build_operator_app(
        make_settings(operator_demo_enabled=True), sessions, gateway
    )
    return app, gateway


@pytest.mark.asyncio
async def test_demo_sign_in_enforces_origin_identity_and_cookie_contract(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app, _gateway = await _seeded_app(sessions)
    async with make_client(app) as client:
        cross_origin = await client.post(
            SESSION_PATH,
            json={"operator_id": "synthetic-operator"},
            headers={"Origin": "https://attacker.invalid"},
        )
        missing_origin = await client.post(
            SESSION_PATH, json={"operator_id": "synthetic-operator"}
        )
        wrong_identity = await client.post(
            SESSION_PATH,
            json={"operator_id": "someone-else"},
            headers={"Origin": OPERATOR_ORIGIN},
        )
        unauthenticated_queue = await client.get(CALLS_PATH)
        response = await client.post(
            SESSION_PATH,
            json={"operator_id": "synthetic-operator"},
            headers={"Origin": OPERATOR_ORIGIN},
        )

    assert cross_origin.status_code == 403
    assert missing_origin.status_code == 403
    assert wrong_identity.status_code == 403
    assert unauthenticated_queue.status_code == 401
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"operator_id", "role", "expires_at"}
    assert response.json()["operator_id"] == "synthetic-operator"
    assert response.json()["role"] == "operator"

    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(
        cookie for cookie in cookies if cookie.startswith("dda_operator_session=")
    )
    csrf_cookie = next(
        cookie for cookie in cookies if cookie.startswith("dda_operator_csrf=")
    )
    for cookie in (session_cookie, csrf_cookie):
        assert "Path=/" in cookie
        assert "SameSite=lax" in cookie
        assert "Max-Age=3600" in cookie
    assert "HttpOnly" in session_cookie
    assert "HttpOnly" not in csrf_cookie


@pytest.mark.asyncio
async def test_operator_demo_end_to_end_flow(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app, gateway = await _seeded_app(sessions)
    async with make_client(app) as client:
        await sign_in_operator(client)
        session_token = client.cookies.get("dda_operator_session")
        csrf_token = client.cookies.get("dda_operator_csrf")
        assert session_token and csrf_token

        queue = await client.get(CALLS_PATH)
        assert queue.status_code == 200, queue.text
        items = queue.json()
        assert {item["call_id"] for item in items} == {
            str(call_id) for call_id in DEMO_CALL_IDS
        }
        languages = {item["call_id"]: item["language"] for item in items}
        assert languages[str(_EN_CALL_ID)] == "en"
        assert languages[str(_AR_CALL_ID)] == "ar"
        for item in items:
            assert set(item) == {
                "call_id",
                "created_at",
                "language",
                "disposition",
                "ticket_count",
                "delivery_health",
                "review_state",
            }
        # The initial queue payload carries no contact, identity, token, or provider value.
        for forbidden in (*REVEALED_VALUES, *IDENTITY_SUBJECTS, PROVIDER_DESCRIPTION):
            assert forbidden not in queue.text

        detail = await client.get(f"{CALLS_PATH}/{_EN_CALL_ID}")
        assert detail.status_code == 200, detail.text
        detail_body = detail.json()
        assert set(detail_body) == {
            "call_id",
            "language",
            "summary",
            "tickets",
            "consent_evidence",
            "delivery",
            "survey",
            "review_state",
        }
        assert detail_body["review_state"] == "open"
        assert detail_body["tickets"][0]["ticket_id"] == TICKET_ID
        for forbidden in (*REVEALED_VALUES, *IDENTITY_SUBJECTS, PROVIDER_DESCRIPTION):
            assert forbidden not in detail.text

        reveal_path = f"{CALLS_PATH}/{_EN_CALL_ID}/contact-reveal"
        reveal_without_csrf = await client.post(reveal_path)
        assert reveal_without_csrf.status_code == 403
        reveal = await client.post(reveal_path, headers=operator_csrf_headers(client))
        assert reveal.status_code == 200, reveal.text
        assert reveal.json() == {
            "full_name": "Synthetic Demo Caller One",
            "email": "synthetic.demo.caller.one@example.invalid",
            "phone_number": "+971500000001",
        }

        note_path = f"{TICKETS_PATH}/{TICKET_ID}/work-notes"
        note_payload = {
            "call_id": str(_EN_CALL_ID),
            "note": "Synthetic demo end-to-end note",
            "reason": "Synthetic demo end-to-end reason",
        }
        note_headers = {**operator_csrf_headers(client), "Idempotency-Key": "demo-e2e-note"}
        note = await client.post(note_path, json=note_payload, headers=note_headers)
        assert note.status_code == 200, note.text
        assert note.json()["idempotency_key"] == "operator:work-note:demo-e2e-note"
        assert note.json()["action"] == "work_note"
        assert note.json()["status"] == "completed"
        notes = note.json()["ticket"]["work_notes"]
        assert notes.count("[dda-operator:operator:work-note:demo-e2e-note]") == 1
        assert BASELINE_NOTES in notes

        escalation_headers = {
            **operator_csrf_headers(client),
            "Idempotency-Key": "demo-e2e-escalation",
        }
        escalation = await client.post(
            f"{TICKETS_PATH}/{TICKET_ID}/escalations",
            json={"call_id": str(_EN_CALL_ID), "reason": "Synthetic demo escalation"},
            headers=escalation_headers,
        )
        assert escalation.status_code == 200, escalation.text
        assert (
            escalation.json()["idempotency_key"]
            == "operator:escalation:demo-e2e-escalation"
        )
        assert escalation.json()["status"] == "completed"

        # A repeated action key returns the original result with no duplicate provider write.
        repeated = await client.post(note_path, json=note_payload, headers=note_headers)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json() == note.json()
        assert len(gateway.update_calls) == 1
        assert len(gateway.escalate_calls) == 1
        assert gateway.close_calls == []

        sign_out = await client.delete(
            SESSION_PATH, headers=operator_csrf_headers(client)
        )
        assert sign_out.status_code == 204, sign_out.text

        # Every secured route fails after sign-out, and no further provider write happens.
        # The sign-out response cleared both cookies, so these requests carry no session.
        queue_after = await client.get(CALLS_PATH)
        reveal_after = await client.post(reveal_path)
        note_after = await client.post(note_path, json=note_payload)
        assert queue_after.status_code == 401
        assert reveal_after.status_code == 401
        assert note_after.status_code == 401
        assert len(gateway.update_calls) == 1
        assert len(gateway.escalate_calls) == 1

    # Replaying the revoked raw token against a fresh client also fails closed.
    async with make_client(app) as replay:
        replayed = await replay.get(
            CALLS_PATH, headers={"Cookie": f"dda_operator_session={session_token}"}
        )
    assert replayed.status_code == 401

    # Audit records exist for each action and contain no revealed value, raw token, or
    # provider response body.
    async with sessions() as session:
        rows = (
            (await session.execute(select(OperatorAuditEventRow)))
            .scalars()
            .all()
        )
    actions = {row.action for row in rows}
    assert {"contact_reveal", "work_note", "escalation"} <= actions
    assert rows
    for row in rows:
        serialized = (
            f"{row.operator_id}|{row.action}|{row.call_id}|{row.ticket_id}|"
            f"{row.reason}|{row.idempotency_key}|{row.status}|{row.provider_reference}"
        )
        for forbidden in (
            *REVEALED_VALUES,
            *IDENTITY_SUBJECTS,
            session_token,
            csrf_token,
            PROVIDER_DESCRIPTION,
            BASELINE_NOTES,
            "[dda-operator:",
        ):
            assert forbidden not in serialized
