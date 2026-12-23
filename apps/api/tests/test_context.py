"""Task 6: single-use context exchange and backend call-session authorization."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from db.models.dda_call_center import Call, CallIdentity
from db.models.dda_call_center import CallSession as CallSessionRow
from dda_call_center import tokens
from dda_call_center.adapters.mocks import (
    MockNotificationGateway,
    MockServiceNowGateway,
    MockUaePassGateway,
)
from dda_call_center.models import CallCreate, Ticket, VerifiedIdentity
from dda_call_center.repositories import CallRepository
from dda_call_center.services import context as context_module
from dda_call_center.services.context import (
    ActionNotAllowedError,
    CallAction,
    CallContextService,
    SessionExpiredError,
)
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    build_dda_app,
    database_url as database_url,
    make_client,
    make_settings,
    sessions as sessions,
)

CONTEXT_PATH = "/call-api/get_call_context"
TICKETS_PATH = "/call-api/list_caller_tickets"


def _identity(subject: str = "synthetic-subject") -> VerifiedIdentity:
    return VerifiedIdentity(
        subject=subject,
        full_name="Synthetic Caller",
        email="synthetic@example.invalid",
        phone_number="+971500000000",
    )


def _ticket(ticket_id: str = "SYNTH0000001") -> Ticket:
    return Ticket(
        ticket_id=ticket_id,
        subject="Synthetic ticket",
        description="Synthetic description",
        state="open",
        sentiment="negative",
    )


def _app(
    sessions: async_sessionmaker[AsyncSession],
    servicenow: MockServiceNowGateway,
    monkeypatch: pytest.MonkeyPatch,
):
    # Task 3 owns atomic consumption. Point its session factory at this test's disposable DB.
    monkeypatch.setattr(tokens, "get_session_maker", lambda: sessions)
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=MockUaePassGateway(identity=_identity()),
        notification_gateway=MockNotificationGateway(),
    )
    app.state.servicenow_gateway = servicenow
    return app


async def _create_call(
    sessions: async_sessionmaker[AsyncSession],
    *,
    subject: str = "synthetic-subject",
    state: str = "inbound",
    verified: bool = True,
) -> uuid.UUID:
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-{uuid.uuid4().hex}",
                language="en",
                state=state,
            )
        )
        if verified:
            identity = _identity(subject)
            session.add(
                CallIdentity(
                    call_id=call.id,
                    subject=identity.subject,
                    full_name=identity.full_name,
                    email=identity.email,
                    phone_number=identity.phone_number,
                    authenticated_at=datetime.now(UTC),
                )
            )
            await session.commit()
        return call.id


def _bearer(session_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {session_id}"}


async def _exchange(client, token: str):
    return await client.post(CONTEXT_PATH, json={"token": token})


@pytest.mark.asyncio
async def test_exchange_returns_only_minimum_context_and_activates_the_call(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions)
    token = await tokens.issue_context_token(call_id)

    async with make_client(app) as client:
        response = await _exchange(client, token)

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {
        "call_session_id",
        "identity",
        "language",
        "tickets",
        "sentiment",
        "allowed_actions",
    }
    assert payload["identity"] == {
        "subject": "synthetic-subject",
        "full_name": "Synthetic Caller",
    }
    assert "email" not in response.text
    assert "phone_number" not in response.text
    assert "genesys_conversation_id" not in response.text
    assert payload["language"] == "en"
    assert payload["sentiment"] == "negative"
    assert payload["tickets"][0]["ticket_id"] == "SYNTH0000001"
    assert set(payload["allowed_actions"]) == {action.value for action in CallAction}
    assert "get_call_context" not in payload["allowed_actions"]
    assert "close_ticket" not in payload["allowed_actions"]
    assert servicenow.list_calls == ["synthetic-subject"]

    async with sessions() as session:
        call = await session.get(Call, call_id)
        session_count = await session.scalar(
            select(func.count()).select_from(CallSessionRow)
        )
    assert call is not None and call.state == "active"
    assert session_count == 1


@pytest.mark.asyncio
async def test_context_token_replay_returns_no_context_and_creates_no_second_session(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions)
    token = await tokens.issue_context_token(call_id)

    async with make_client(app) as client:
        first = await _exchange(client, token)
        replay = await _exchange(client, token)

    assert first.status_code == 200
    assert replay.status_code == 403
    assert set(replay.json()) == {"detail"}
    assert "synthetic-subject" not in replay.text
    assert "SYNTH0000001" not in replay.text
    assert "call_session_id" not in replay.text
    async with sessions() as session:
        count = await session.scalar(select(func.count()).select_from(CallSessionRow))
    assert count == 1
    assert servicenow.list_calls == ["synthetic-subject"]


@pytest.mark.asyncio
async def test_concurrent_context_exchange_has_exactly_one_winner(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions)
    token = await tokens.issue_context_token(call_id)

    async with make_client(app) as first_client, make_client(app) as second_client:
        first, second = await asyncio.gather(
            _exchange(first_client, token), _exchange(second_client, token)
        )

    assert sorted([first.status_code, second.status_code]) == [200, 403]
    async with sessions() as session:
        count = await session.scalar(select(func.count()).select_from(CallSessionRow))
    assert count == 1
    assert servicenow.list_calls == ["synthetic-subject"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "verified"), [("inbound", False), ("ended", True), ("transferred", True)]
)
async def test_exchange_fails_closed_without_identity_or_an_exchangeable_call_state(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    verified: bool,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions, state=state, verified=verified)
    token = await tokens.issue_context_token(call_id)

    async with make_client(app) as client:
        response = await _exchange(client, token)

    assert response.status_code == 403
    assert set(response.json()) == {"detail"}
    assert servicenow.list_calls == []
    async with sessions() as session:
        call = await session.get(Call, call_id)
    assert call is not None and call.state == state


@pytest.mark.asyncio
async def test_require_call_session_rejects_expiry_at_the_exact_boundary(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions)
    token = await tokens.issue_context_token(call_id)
    async with make_client(app) as client:
        exchanged = await _exchange(client, token)
    session_id = exchanged.json()["call_session_id"]

    async with sessions() as session:
        row = await session.scalar(select(CallSessionRow))
        assert row is not None
        expiry = datetime.now(UTC) + timedelta(minutes=5)
        await session.execute(
            update(CallSessionRow)
            .where(CallSessionRow.id == row.id)
            .values(expires_at=expiry)
        )
        await session.commit()
        monkeypatch.setattr(context_module, "_now", lambda: expiry)
        service = CallContextService(session, servicenow)
        with pytest.raises(SessionExpiredError):
            await service.require_call_session(
                session_id, CallAction.LIST_CALLER_TICKETS
            )


@pytest.mark.asyncio
async def test_require_call_session_rejects_actions_outside_the_allowlist(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions)
    token = await tokens.issue_context_token(call_id)
    async with make_client(app) as client:
        exchanged = await _exchange(client, token)
    session_id = exchanged.json()["call_session_id"]

    async with sessions() as session:
        service = CallContextService(session, servicenow)
        with pytest.raises(ActionNotAllowedError):
            await service.require_call_session(session_id, "close_ticket")


@pytest.mark.asyncio
async def test_later_operation_revalidates_expiry_against_the_backend(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servicenow = MockServiceNowGateway([_ticket()])
    app = _app(sessions, servicenow, monkeypatch)
    call_id = await _create_call(sessions)
    token = await tokens.issue_context_token(call_id)
    async with make_client(app) as client:
        exchanged = await _exchange(client, token)
        session_id = exchanged.json()["call_session_id"]
        servicenow.list_calls.clear()
        async with sessions() as session:
            row = await session.scalar(select(CallSessionRow))
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

        response = await client.get(TICKETS_PATH, headers=_bearer(session_id))

    assert response.status_code == 403
    assert set(response.json()) == {"detail"}
    assert servicenow.list_calls == []
