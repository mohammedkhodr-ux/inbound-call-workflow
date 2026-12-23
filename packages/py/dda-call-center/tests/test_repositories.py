import asyncio
import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import db.models  # noqa: F401  (import populates SQLModel.metadata)
import env.db
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from db import create_engine
from db.models.dda_call_center import (
    CallContextToken,
    CallIdentity,
    CallSession,
    Notification,
    SurveyResponse,
    TicketAction,
    WebhookEvent,
)
from dda_call_center.models import (
    CallCreate,
    CallRecord,
    CallSession as CallSessionDTO,
    CallSummary,
    ConsentEvidence,
    DeliveryResult,
    EmailMessage,
    SmsMessage,
    Ticket,
    TicketCreate,
    TicketUpdate,
    TranscriptTurn,
    VerifiedIdentity,
    WebhookEventCreate,
)
from dda_call_center.repositories import CallRepository
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

DB_PROJECT = Path(__file__).resolve().parents[2] / "db"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"


async def _admin(url: str, statement: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


@pytest.fixture
def database_url() -> Iterator[str]:
    base_url = os.environ.get(TEST_DATABASE_URL)
    if not base_url:
        pytest.skip(
            f"{TEST_DATABASE_URL} is not set; skipping live-Postgres repository tests"
        )

    name = f"dda_repositories_{uuid.uuid4().hex[:12]}"
    asyncio.run(_admin(base_url, f'CREATE DATABASE "{name}"'))
    url = make_url(base_url).set(database=name).render_as_string(hide_password=False)
    config = Config(str(DB_PROJECT / "alembic.ini"))
    config.set_main_option(
        "script_location", str(DB_PROJECT / "src" / "db" / "migrations")
    )
    config.set_main_option("prepend_sys_path", str(DB_PROJECT / "src"))
    previous_url = env.db.env.database_url
    env.db.env.database_url = url
    try:
        command.upgrade(config, "heads")
        yield url
    finally:
        env.db.env.database_url = previous_url
        asyncio.run(_admin(base_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest_asyncio.fixture
async def sessions(
    database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(database_url, poolclass=NullPool)
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    try:
        yield factory
    finally:
        await engine.dispose()


def _call_create() -> CallCreate:
    return CallCreate(
        genesys_conversation_id=f"synthetic-{uuid.uuid4().hex}", language="en"
    )


def _webhook_event(**overrides: object) -> WebhookEventCreate:
    values: dict[str, object] = {
        "provider": "mistral",
        "session_id": f"synthetic-session-{uuid.uuid4().hex}",
        "event": "call_ended",
        "payload_hash": hashlib.sha256(b"synthetic webhook").hexdigest(),
    }
    values.update(overrides)
    return WebhookEventCreate.model_validate(values)


@pytest.mark.asyncio
async def test_call_repository_persists_and_gets_a_call(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    create = _call_create()
    async with sessions() as session:
        created = await CallRepository(session).create(create)

    assert isinstance(created, CallRecord)
    assert created.genesys_conversation_id == create.genesys_conversation_id
    assert created.language == "en"
    assert created.state == "inbound"
    assert created.created_at.tzinfo is not None

    async with sessions() as session:
        repository = CallRepository(session)
        fetched = await repository.get(created.id)
        missing = await repository.get(uuid.uuid4())

    assert fetched == created
    assert missing is None


@pytest.mark.asyncio
async def test_duplicate_session_id_and_event_returns_true_then_false(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    event = _webhook_event()
    async with sessions() as session:
        repository = CallRepository(session)
        first = await repository.record_webhook(event)
        second = await repository.record_webhook(event)

    assert first is True
    assert second is False

    async with sessions() as session:
        count = await session.scalar(select(func.count()).select_from(WebhookEvent))
    assert count == 1


@pytest.mark.asyncio
async def test_duplicate_provider_event_id_returns_true_then_false(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    event = _webhook_event(
        session_id=None, event_id=f"synthetic-event-{uuid.uuid4().hex}"
    )
    async with sessions() as session:
        repository = CallRepository(session)
        first = await repository.record_webhook(event)
        second = await repository.record_webhook(event)

    assert (first, second) == (True, False)


@pytest.mark.asyncio
async def test_every_spec_entity_persists(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    async with sessions() as session:
        call = await CallRepository(session).create(_call_create())
        rows = [
            CallIdentity(
                call_id=call.id,
                subject="synthetic-uaepass-subject",
                full_name="Synthetic Caller",
                authenticated_at=now,
            ),
            CallContextToken(
                call_id=call.id,
                token_hash=hashlib.sha256(b"synthetic context token").hexdigest(),
                expires_at=now + timedelta(minutes=5),
            ),
            CallSession(
                call_id=call.id,
                session_id_hash=hashlib.sha256(b"synthetic call session").hexdigest(),
                expires_at=now + timedelta(minutes=15),
                allowed_actions=["list_caller_tickets", "get_ticket_details"],
            ),
            TicketAction(
                call_id=call.id,
                ticket_id="INC0010001",
                action_type="escalate",
                reason="Synthetic reason",
                result={"state": "open"},
                idempotency_key=f"synthetic-action-{uuid.uuid4().hex}",
            ),
            Notification(
                call_id=call.id,
                channel="email",
                template_version="synthetic-v1",
                idempotency_key=f"synthetic-notification-{uuid.uuid4().hex}",
                delivery_state="sent",
                provider_reference="synthetic-provider-reference",
            ),
            SurveyResponse(call_id=call.id, rating=5, comment="Synthetic feedback"),
        ]
        session.add_all(rows)
        await session.commit()
        row_ids = [row.id for row in rows]

    async with sessions() as session:
        persisted = [
            await session.get(type(row), row_id)
            for row, row_id in zip(rows, row_ids, strict=True)
        ]

    assert all(row is not None for row in persisted)
    identity, token, call_session, action, notification, survey = persisted
    assert identity is not None and identity.subject == "synthetic-uaepass-subject"
    assert token is not None and token.consumed_at is None
    assert call_session is not None and call_session.allowed_actions == [
        "list_caller_tickets",
        "get_ticket_details",
    ]
    assert action is not None and action.result == {"state": "open"}
    assert (
        notification is not None
        and notification.provider_reference == "synthetic-provider-reference"
    )
    assert survey is not None and survey.rating == 5


@pytest.mark.parametrize(
    "dto",
    [
        VerifiedIdentity(subject="synthetic-subject", full_name="Synthetic Caller"),
        Ticket(
            ticket_id="INC0010001",
            subject="Synthetic subject",
            description="Synthetic description",
            state="open",
        ),
        TicketCreate(
            caller_subject="synthetic-subject",
            subject="Synthetic subject",
            description="Synthetic description",
        ),
        TicketUpdate(work_notes="Synthetic notes"),
        CallSessionDTO(
            call_id=uuid.uuid4(),
            session_id="synthetic-session",
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
            allowed_actions=("list_caller_tickets",),
        ),
        CallSummary(language="en", summary="Synthetic summary", disposition="resolved"),
        ConsentEvidence(
            ticket_id="INC0010001",
            question="Should I close INC0010001?",
            answer="Yes, close that ticket.",
            turn_index=4,
        ),
        TranscriptTurn(speaker="caller", text="Synthetic transcript"),
        DeliveryResult(
            channel="email",
            idempotency_key="synthetic-delivery",
            state="sent",
            provider_reference="synthetic-provider",
        ),
        EmailMessage(
            to="synthetic@example.invalid",
            subject="Synthetic subject",
            body="Synthetic body",
            language="en",
        ),
        SmsMessage(to="+971000000000", body="Synthetic body", language="en"),
    ],
)
def test_shared_dtos_round_trip(dto: BaseModel) -> None:
    assert type(dto).model_validate(dto.model_dump()) == dto
