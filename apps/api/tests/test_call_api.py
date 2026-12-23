"""Task 6: authenticated Call API routes and the exact voice-tool OpenAPI allowlist."""

import uuid
from pathlib import Path

import pytest
import yaml
from db.models.dda_call_center import Call, CallIdentity, TicketAction
from db.models.dda_call_center import CallSession as CallSessionRow
from dda_call_center import tokens
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import Ticket
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    database_url as database_url,
    make_client,
    sessions as sessions,
)
from test_context import (
    CONTEXT_PATH,
    TICKETS_PATH,
    _app,
    _bearer,
    _create_call,
    _exchange,
    _ticket,
)

ALLOWED_OPERATIONS = {
    "get_call_context",
    "list_caller_tickets",
    "get_ticket_details",
    "create_ticket",
    "update_ticket",
    "escalate_ticket",
    "record_closure_response",
    "transfer_call",
    "hang_up",
}
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "options", "head", "trace"}


class _ScopedServiceNow(MockServiceNowGateway):
    """Honor the gateway contract's subject scoping while retaining its call recording."""

    def __init__(self, tickets_by_subject: dict[str, list[Ticket]]) -> None:
        self._tickets_by_subject = tickets_by_subject
        super().__init__(
            ticket
            for tickets in tickets_by_subject.values()
            for ticket in tickets
        )

    async def list_tickets(self, subject: str) -> list[Ticket]:
        self.list_calls.append(subject)
        self._raise_if_configured()
        return list(self._tickets_by_subject.get(subject, []))


async def _prepare_session(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    servicenow: MockServiceNowGateway,
    *,
    subject: str = "synthetic-subject",
) -> tuple[object, uuid.UUID, str]:
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions, subject=subject)
    token = await tokens.issue_context_token(call_id)
    async with make_client(app) as client:  # type: ignore[arg-type]
        exchanged = await _exchange(client, token)
    assert exchanged.status_code == 200
    return app, call_id, exchanged.json()["call_session_id"]


def _operations(document: dict) -> dict[str, tuple[str, str]]:
    return {
        operation["operationId"]: (path, method)
        for path, path_item in document["paths"].items()
        for method, operation in path_item.items()
        if method in HTTP_METHODS
    }


@pytest.mark.asyncio
async def test_later_operations_reject_missing_malformed_and_unknown_credentials(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, _, _ = await _prepare_session(sessions, monkeypatch, servicenow)
    servicenow.list_calls.clear()

    async with make_client(app) as client:  # type: ignore[arg-type]
        missing = await client.get(TICKETS_PATH)
        malformed = await client.get(
            TICKETS_PATH, headers={"Authorization": "Basic synthetic"}
        )
        unknown = await client.get(
            TICKETS_PATH, headers=_bearer("synthetic-unknown-session")
        )

    assert [missing.status_code, malformed.status_code, unknown.status_code] == [
        401,
        401,
        401,
    ]
    for response in (missing, malformed, unknown):
        assert set(response.json()) == {"detail"}
        assert "synthetic-subject" not in response.text
        assert "SYNTH0000001" not in response.text
    assert servicenow.list_calls == []


@pytest.mark.asyncio
async def test_list_and_details_use_only_the_verified_subject_and_owned_tickets(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = _ticket("SYNTH-OWN")
    other = _ticket("SYNTH-OTHER")
    servicenow = _ScopedServiceNow(
        {"synthetic-subject": [own], "other-subject": [other]}
    )
    app, _, session_id = await _prepare_session(sessions, monkeypatch, servicenow)
    servicenow.list_calls.clear()

    async with make_client(app) as client:  # type: ignore[arg-type]
        listed = await client.get(TICKETS_PATH, headers=_bearer(session_id))
        details = await client.get(
            "/call-api/get_ticket_details/SYNTH-OWN", headers=_bearer(session_id)
        )

    assert listed.status_code == 200
    assert [ticket["ticket_id"] for ticket in listed.json()] == ["SYNTH-OWN"]
    assert details.status_code == 200
    assert details.json()["ticket_id"] == "SYNTH-OWN"
    assert servicenow.list_calls == ["synthetic-subject", "synthetic-subject"]
    assert servicenow.get_calls == ["SYNTH-OWN"]


@pytest.mark.asyncio
async def test_cross_call_ticket_reads_and_actions_fail_before_gateway_access(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = _ticket("SYNTH-OWN")
    other = _ticket("SYNTH-OTHER").model_copy(
        update={"subject": "Other caller private subject"}
    )
    servicenow = _ScopedServiceNow(
        {"synthetic-subject": [own], "other-subject": [other]}
    )
    app, call_id, session_id = await _prepare_session(
        sessions, monkeypatch, servicenow
    )
    servicenow.list_calls.clear()

    async with make_client(app) as client:  # type: ignore[arg-type]
        responses = [
            await client.get(
                "/call-api/get_ticket_details/SYNTH-OTHER",
                headers=_bearer(session_id),
            ),
            await client.patch(
                "/call-api/update_ticket/SYNTH-OTHER",
                headers=_bearer(session_id),
                json={"description": "attacker-controlled"},
            ),
            await client.post(
                "/call-api/escalate_ticket/SYNTH-OTHER",
                headers=_bearer(session_id),
                json={"reason": "attacker-controlled"},
            ),
            await client.post(
                "/call-api/record_closure_response/SYNTH-OTHER",
                headers=_bearer(session_id),
                json={"question": "Close it?", "answer": "yes"},
            ),
        ]

    assert [response.status_code for response in responses] == [403, 403, 403, 403]
    for response in responses:
        assert set(response.json()) == {"detail"}
        assert "Other caller private subject" not in response.text
    assert servicenow.get_calls == []
    assert servicenow.update_calls == []
    assert servicenow.escalate_calls == []
    assert servicenow.close_calls == []
    async with sessions() as session:
        actions = await session.scalar(
            select(TicketAction).where(TicketAction.call_id == call_id)
        )
    assert actions is None


@pytest.mark.asyncio
async def test_create_derives_caller_identity_and_rejects_supplied_identity(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway()
    app, _, session_id = await _prepare_session(sessions, monkeypatch, servicenow)

    async with make_client(app) as client:  # type: ignore[arg-type]
        forged = await client.post(
            "/call-api/create_ticket",
            headers=_bearer(session_id),
            json={
                "subject": "Synthetic request",
                "description": "Synthetic description",
                "caller_subject": "attacker-subject",
            },
        )
        created = await client.post(
            "/call-api/create_ticket",
            headers=_bearer(session_id),
            json={
                "subject": "Synthetic request",
                "description": "Synthetic description",
            },
        )

    assert forged.status_code == 422
    assert created.status_code == 200
    assert len(servicenow.create_calls) == 1
    assert servicenow.create_calls[0].caller_subject == "synthetic-subject"
    assert servicenow.create_calls[0].caller_subject != "attacker-subject"


@pytest.mark.asyncio
async def test_action_scope_is_revalidated_against_the_current_backend_row(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, _, session_id = await _prepare_session(sessions, monkeypatch, servicenow)
    async with sessions() as session:
        row = await session.scalar(select(CallSessionRow))
        assert row is not None
        row.allowed_actions = [
            action for action in row.allowed_actions if action != "escalate_ticket"
        ]
        await session.commit()
    servicenow.escalate_calls.clear()

    async with make_client(app) as client:  # type: ignore[arg-type]
        response = await client.post(
            "/call-api/escalate_ticket/SYNTH0000001",
            headers=_bearer(session_id),
            json={"reason": "Synthetic escalation"},
        )

    assert response.status_code == 403
    assert servicenow.escalate_calls == []


@pytest.mark.asyncio
async def test_verified_identity_is_revalidated_on_every_later_operation(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, call_id, session_id = await _prepare_session(
        sessions, monkeypatch, servicenow
    )
    async with sessions() as session:
        identity = await session.scalar(
            select(CallIdentity).where(CallIdentity.call_id == call_id)
        )
        assert identity is not None
        await session.delete(identity)
        await session.commit()
    servicenow.list_calls.clear()

    async with make_client(app) as client:  # type: ignore[arg-type]
        response = await client.get(TICKETS_PATH, headers=_bearer(session_id))

    assert response.status_code == 403
    assert servicenow.list_calls == []


@pytest.mark.asyncio
async def test_update_cannot_be_used_as_a_close_ticket_backdoor(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, _, session_id = await _prepare_session(sessions, monkeypatch, servicenow)

    async with make_client(app) as client:  # type: ignore[arg-type]
        closed = await client.patch(
            "/call-api/update_ticket/SYNTH0000001",
            headers=_bearer(session_id),
            json={"state": "closed"},
        )
        updated = await client.patch(
            "/call-api/update_ticket/SYNTH0000001",
            headers=_bearer(session_id),
            json={"work_notes": "Synthetic work note"},
        )

    assert closed.status_code == 422
    assert updated.status_code == 200
    assert len(servicenow.update_calls) == 1
    assert servicenow.update_calls[0][1].state is None
    assert servicenow.close_calls == []


@pytest.mark.asyncio
async def test_record_closure_response_records_evidence_without_closing(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, call_id, session_id = await _prepare_session(
        sessions, monkeypatch, servicenow
    )

    async with make_client(app) as client:  # type: ignore[arg-type]
        response = await client.post(
            "/call-api/record_closure_response/SYNTH0000001",
            headers=_bearer(session_id),
            json={
                "question": "Should synthetic ticket SYNTH0000001 be closed?",
                "answer": "yes",
            },
        )
        repeated = await client.post(
            "/call-api/record_closure_response/SYNTH0000001",
            headers=_bearer(session_id),
            json={
                "question": "Should synthetic ticket SYNTH0000001 be closed?",
                "answer": "yes",
            },
        )

    assert response.status_code == 200
    assert repeated.status_code == 200
    assert response.json() == {
        "ticket_id": "SYNTH0000001",
        "response_recorded": True,
    }
    assert servicenow.close_calls == []
    async with sessions() as session:
        action = await session.scalar(
            select(TicketAction).where(TicketAction.call_id == call_id)
        )
    assert action is not None
    assert action.action_type == "record_closure_response"
    assert action.ticket_id == "SYNTH0000001"
    assert action.reason == "yes"
    async with sessions() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(TicketAction)
            .where(TicketAction.call_id == call_id)
        )
    assert count == 1


@pytest.mark.asyncio
async def test_transfer_is_an_authenticated_active_to_transferred_transition(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, call_id, session_id = await _prepare_session(
        sessions, monkeypatch, servicenow
    )
    del app.state.servicenow_gateway  # type: ignore[attr-defined]

    async with make_client(app) as client:  # type: ignore[arg-type]
        transferred = await client.post(
            "/call-api/transfer_call", headers=_bearer(session_id)
        )
        app.state.servicenow_gateway = servicenow  # type: ignore[attr-defined]
        later = await client.get(TICKETS_PATH, headers=_bearer(session_id))

    assert transferred.status_code == 200
    assert transferred.json() == {"state": "transferred"}
    assert later.status_code == 403
    async with sessions() as session:
        call = await session.get(Call, call_id)
    assert call is not None
    assert call.state == "transferred"
    assert call.disposition == "transferred"


@pytest.mark.asyncio
async def test_hang_up_is_an_authenticated_active_to_ended_transition(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app, call_id, session_id = await _prepare_session(
        sessions, monkeypatch, servicenow
    )
    del app.state.servicenow_gateway  # type: ignore[attr-defined]

    async with make_client(app) as client:  # type: ignore[arg-type]
        ended = await client.post(
            "/call-api/hang_up", headers=_bearer(session_id)
        )
        repeated = await client.post(
            "/call-api/hang_up", headers=_bearer(session_id)
        )

    assert ended.status_code == 200
    assert ended.json() == {"state": "ended"}
    assert repeated.status_code == 403
    async with sessions() as session:
        call = await session.get(Call, call_id)
    assert call is not None
    assert call.state == "ended"
    assert call.disposition == "completed"
    assert call.ended_at is not None


def test_openapi_exposes_exactly_the_spec_allowlist_and_no_close_operation(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(sessions, MockServiceNowGateway(), monkeypatch)
    spec_path = Path(__file__).resolve().parents[3] / "openapi" / "call-api.yaml"
    document = yaml.safe_load(spec_path.read_text())
    static_operations = _operations(document)
    served_operations = {
        operation_id: location
        for operation_id, location in _operations(app.openapi()).items()
        if location[0].startswith("/call-api/")
    }

    assert set(static_operations) == ALLOWED_OPERATIONS
    assert served_operations == static_operations
    assert "close_ticket" not in static_operations
    assert all(
        "close_ticket" not in path and "close-ticket" not in path
        for path in document["paths"]
    )
    assert CONTEXT_PATH in document["paths"]
