"""Task 10 wiring: end-to-end reconciler notification dispatch (plan task 10 corrections).

Proves the production wiring against disposable Postgres (DDA_TEST_DATABASE_URL) and synthetic
gateways only: Genesys disposition delivery precedes email/SMS dispatch, outbox completion
follows the persisted delivery states, retries never duplicate a message, unsettled channels
follow the Task 9 failed/review rules without blind resend, and the signed survey link embedded
in a notification resolves through the registered API route. No real email, SMS, Genesys, or
Mistral system is ever reached; every credential and key below is synthetic.
"""

import asyncio
import os
import re
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import db.models  # noqa: F401  (import populates SQLModel.metadata)
import env.db
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from db import create_engine
from db.models.dda_call_center import Call, CallIdentity, Notification, WrapupOutbox
from db.models.dda_call_center import SurveyResponse as SurveyResponseRow
from dda_call_center.adapters.mocks import MockNotificationGateway
from dda_call_center.adapters.notifications import NotificationConfigurationError
from dda_call_center.models import (
    CallCreate,
    CallSummary,
    DeliveryResult,
    EmailMessage,
    GenesysDisposition,
    NotificationDispatch,
    ReconcileResult,
    SmsMessage,
    WebhookEventCreate,
    WorkflowExecution,
    WrapupResult,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.notifications import (
    NotificationRepository,
    notification_key,
)
from dda_call_center.services.outbox import WrapupOutboxRepository
from dda_call_center.services.reconciler import WrapupReconciler
from dda_call_center.templates.email import EMAIL_TEMPLATE_VERSION
from env.dda_call_center import Settings
from env.telemetry import env as telemetry_env
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import text
from worker.entrypoints import reconciler as reconciler_entrypoint
from worker.entrypoints.reconciler import (
    build_production_reconciler,
    build_production_reconciler_from_env,
)

# Importing api.main builds the module-level app, so telemetry is disabled before any api import
# (the api import itself stays lazy inside _build_app).
telemetry_env.telemetry_enabled = False

DB_PROJECT = Path(__file__).resolve().parents[3] / "packages" / "py" / "db"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"
SURVEY_KEY = "synthetic-survey-key-with-at-least-32-bytes"
SURVEY_BASE_URL = "https://dda.synthetic.invalid"
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _use_survey_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SURVEY_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")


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
        pytest.skip(f"{TEST_DATABASE_URL} is not set; skipping live-Postgres integration tests")
    name = f"dda_notify_{uuid4().hex[:12]}"
    asyncio.run(_admin(base_url, f'CREATE DATABASE "{name}"'))
    url = make_url(base_url).set(database=name).render_as_string(hide_password=False)
    config = Config(str(DB_PROJECT / "alembic.ini"))
    config.set_main_option("script_location", str(DB_PROJECT / "src" / "db" / "migrations"))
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
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(database_url, poolclass=NullPool)
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    try:
        yield factory
    finally:
        await engine.dispose()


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
    def __init__(self, result: WrapupResult) -> None:
        self.result = result
        self.executions: dict[str, WorkflowExecution] = {}
        self.start_calls: list[str] = []

    async def get_execution(self, execution_id: str) -> WorkflowExecution | None:
        return self.executions.get(execution_id)

    async def start_execution(
        self, *, workflow_identifier: str, input: dict, execution_id: str
    ) -> WorkflowExecution:
        self.start_calls.append(execution_id)
        execution = WorkflowExecution(
            execution_id=execution_id,
            status="COMPLETED",
            result=self.result.model_dump(mode="json"),
        )
        self.executions[execution_id] = execution
        return execution


class OrderedGenesys:
    """Genesys fake logging into the shared order list; re-read returns the recorded value."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.current: GenesysDisposition | None = None
        self.send_calls: list[tuple[GenesysDisposition, str]] = []

    async def get_disposition(self, conversation_id: str) -> GenesysDisposition | None:
        return self.current

    async def send_disposition(
        self, disposition: GenesysDisposition, idempotency_key: str
    ) -> DeliveryResult:
        self.order.append("genesys")
        self.send_calls.append((disposition, idempotency_key))
        self.current = disposition.model_copy(
            update={"provider_reference": "synthetic-genesys-1"}
        )
        return DeliveryResult(
            channel="genesys_disposition",
            idempotency_key=idempotency_key,
            state="sent",
            provider_reference="synthetic-genesys-1",
        )


class OrderedNotificationGateway:
    """Email/SMS fake with read-back, idempotency-key dedup, and order logging."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.email_calls: list[tuple[EmailMessage, str]] = []
        self.sms_calls: list[tuple[SmsMessage, str]] = []
        self._email: dict[str, DeliveryResult] = {}
        self._sms: dict[str, DeliveryResult] = {}
        self._references = 0

    def _record(
        self, channel: str, key: str, store: dict[str, DeliveryResult]
    ) -> DeliveryResult:
        existing = store.get(key)
        if existing is not None:
            return existing
        self._references += 1
        result = DeliveryResult(
            channel=channel,
            idempotency_key=key,
            state="sent",
            provider_reference=f"synthetic-{channel}-{self._references}",
        )
        store[key] = result
        return result

    async def send_email(self, message: EmailMessage, idempotency_key: str) -> DeliveryResult:
        self.order.append("email")
        self.email_calls.append((message, idempotency_key))
        return self._record("email", idempotency_key, self._email)

    async def send_sms(self, message: SmsMessage, idempotency_key: str) -> DeliveryResult:
        self.order.append("sms")
        self.sms_calls.append((message, idempotency_key))
        return self._record("sms", idempotency_key, self._sms)

    async def get_email_delivery(self, idempotency_key: str) -> DeliveryResult | None:
        return self._email.get(idempotency_key)

    async def get_sms_delivery(self, idempotency_key: str) -> DeliveryResult | None:
        return self._sms.get(idempotency_key)


def _result(call_id: UUID) -> WrapupResult:
    summary = CallSummary(
        language="en",
        summary="caller: my ticket INC0000001 is resolved",
        disposition="closed",
        ticket_id="INC0000001",
    )
    return WrapupResult(
        call_id=call_id,
        disposition="closed",
        ticket_action="close",
        ticket_id="INC0000001",
        summary=summary,
        notification_dispatch=NotificationDispatch(
            call_id=call_id, summary=summary, disposition="closed"
        ),
    )


async def _create_call(
    sessions: async_sessionmaker[AsyncSession], *, language: str = "en"
) -> Call:
    async with sessions() as session:
        record = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-conversation-{uuid4().hex}",
                mistral_session_id=f"synthetic-session-{uuid4().hex}",
                language=language,
                state="ended",
            )
        )
        return await session.get(Call, record.id)


async def _add_identity(
    sessions: async_sessionmaker[AsyncSession],
    call_id: UUID,
    *,
    email: str | None = None,
    phone: str | None = None,
) -> None:
    async with sessions() as session:
        session.add(
            CallIdentity(
                call_id=call_id,
                subject="synthetic-uaepass-subject",
                email=email,
                phone_number=phone,
            )
        )
        await session.commit()


async def _enqueue(sessions: async_sessionmaker[AsyncSession], call: Call) -> None:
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


async def _outbox_row(
    sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> WrapupOutbox:
    async with sessions() as session:
        row = await session.scalar(
            select(WrapupOutbox).where(WrapupOutbox.call_id == call_id)
        )
    assert row is not None
    return row


async def _notification_states(
    sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> dict[str, str]:
    async with sessions() as session:
        rows = await session.scalars(
            select(Notification).where(Notification.call_id == call_id)
        )
        return {row.channel: row.delivery_state for row in rows}


def _build_app(sessions: async_sessionmaker[AsyncSession]):
    # Lazy: importing api.main constructs the module-level app; telemetry is disabled above.
    from api.dda import create_app
    from dda_call_center.db import get_session
    from fastapi import FastAPI

    app: FastAPI = create_app(Settings(survey_base_url=SURVEY_BASE_URL))

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    return app


def _production_reconciler(
    sessions: async_sessionmaker[AsyncSession],
    *,
    executions: FakeExecutions,
    genesys: OrderedGenesys,
    gateway,
    now: Clock,
) -> WrapupReconciler:
    """Build through the production composition factory with synthetic gateways."""

    return build_production_reconciler(
        sessions,
        settings=Settings(survey_base_url=SURVEY_BASE_URL),
        executions=executions,
        genesys=genesys,
        email=gateway,
        sms=gateway,
        now=now,
    )


@pytest.mark.asyncio
async def test_reconciler_orders_genesys_then_notifications_then_outbox_completion(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    order: list[str] = []
    call = await _create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    await _enqueue(sessions, call)
    genesys = OrderedGenesys(order)
    gateway = OrderedNotificationGateway(order)
    reconciler = _production_reconciler(
        sessions,
        executions=FakeExecutions(_result(call.id)),
        genesys=genesys,
        gateway=gateway,
        now=Clock(),
    )
    original_complete = WrapupOutboxRepository.complete

    async def logged_complete(self, claim) -> None:
        order.append("outbox-complete")
        await original_complete(self, claim)

    monkeypatch.setattr(WrapupOutboxRepository, "complete", logged_complete)

    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    # Genesys disposition delivery precedes email/SMS dispatch; outbox completion follows.
    assert order == ["genesys", "email", "sms", "outbox-complete"]
    assert len(genesys.send_calls) == 1
    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1
    assert await _notification_states(sessions, call.id) == {
        "genesys_disposition": "sent",
        "email": "sent",
        "sms": "sent",
    }
    assert (await _outbox_row(sessions, call.id)).state == "completed"

    # The signed survey link embedded in the notification resolves through the registered route.
    import httpx

    body = gateway.email_calls[0][0].body
    match = re.search(rf"{re.escape(SURVEY_BASE_URL)}(/survey/[A-Za-z0-9_\-.]+)", body)
    assert match is not None
    path = match.group(1)
    app = _build_app(sessions)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert 'lang="en"' in response.text
    assert "<form" in response.text


@pytest.mark.asyncio
async def test_crash_after_dispatch_before_outbox_completion_retries_without_duplicates(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    order: list[str] = []
    call = await _create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    await _enqueue(sessions, call)
    genesys = OrderedGenesys(order)
    gateway = OrderedNotificationGateway(order)
    clock = Clock()
    reconciler = _production_reconciler(
        sessions,
        executions=FakeExecutions(_result(call.id)),
        genesys=genesys,
        gateway=gateway,
        now=clock,
    )
    original_complete = WrapupOutboxRepository.complete
    crashed = False

    async def crash_once(self, claim) -> None:
        nonlocal crashed
        if not crashed:
            crashed = True
            raise CrashSimulation()
        await original_complete(self, claim)

    monkeypatch.setattr(WrapupOutboxRepository, "complete", crash_once)

    with pytest.raises(CrashSimulation):
        await reconciler.reconcile_once()
    assert len(genesys.send_calls) == 1
    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1

    clock.advance()
    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    # The retry re-reads recorded state instead of repeating any provider send.
    assert len(genesys.send_calls) == 1
    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1
    assert (await _outbox_row(sessions, call.id)).state == "completed"


@pytest.mark.asyncio
async def test_unsettled_channel_follows_failed_review_rules_without_blind_resend(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await _create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)
    await _enqueue(sessions, call)
    # A previous attempt left a pending email intent whose provider outcome is unknown.
    async with sessions() as session:
        record, created = await NotificationRepository(session).ensure_pending(
            call.id, "email", notification_key(call.id, "email"), EMAIL_TEMPLATE_VERSION
        )
        assert created is True
        assert record.delivery_state == "pending"
    genesys = OrderedGenesys([])
    gateway = MockNotificationGateway()  # no read-back: the provider cannot prove prior delivery
    reconciler = _production_reconciler(
        sessions,
        executions=FakeExecutions(_result(call.id)),
        genesys=genesys,
        gateway=gateway,
        now=Clock(),
    )

    first = await reconciler.reconcile_once()
    assert first.state == "retrying"
    assert gateway.email_calls == []
    assert (await _outbox_row(sessions, call.id)).state == "pending"

    second = await reconciler.reconcile_once()
    assert second.state == "retrying"
    third = await reconciler.reconcile_once()
    assert third.state == "failed"

    row = await _outbox_row(sessions, call.id)
    assert row.state == "failed"
    states = await _notification_states(sessions, call.id)
    # The unsettled intent is preserved for human review; nothing was blindly resent.
    assert states["email"] == "pending"
    assert states["sms"] == "skipped"
    assert gateway.email_calls == []
    assert len(genesys.send_calls) == 1
    async with sessions() as session:
        call_row = await session.get(Call, call.id)
        assert call_row is not None
        assert call_row.disposition == "review_required"
        survey_rows = await session.scalars(
            select(SurveyResponseRow).where(SurveyResponseRow.call_id == call.id)
        )
        assert list(survey_rows) == []


# --- Executable production startup ---------------------------------------------


@pytest.mark.asyncio
async def test_executable_startup_composition_reaches_notification_dispatch(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The composition path main() calls reaches NotificationDispatcher.dispatch."""
    _use_survey_key(monkeypatch)
    order: list[str] = []
    call = await _create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    await _enqueue(sessions, call)
    genesys = OrderedGenesys(order)
    gateway = OrderedNotificationGateway(order)

    reconciler = build_production_reconciler_from_env(
        settings=Settings(survey_base_url=SURVEY_BASE_URL),
        sessions=sessions,
        executions=FakeExecutions(_result(call.id)),
        genesys=genesys,
        email=gateway,
        sms=gateway,
        now=Clock(),
    )

    outcome = await reconciler.reconcile_once()

    assert outcome.state == "completed"
    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1
    assert order[:2] == ["genesys", "email"]


@pytest.mark.asyncio
async def test_main_constructs_the_reconciler_through_the_production_composition_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main() with no injection builds via the production composition factory."""

    class StopLoop(BaseException):
        pass

    class SentinelReconciler:
        def __init__(self) -> None:
            self.calls = 0

        async def reconcile_once(self) -> ReconcileResult:
            self.calls += 1
            raise StopLoop()

    sentinel = SentinelReconciler()
    composition_calls: list[str] = []

    def fake_from_env():
        composition_calls.append("composition")
        return sentinel

    monkeypatch.setattr(
        reconciler_entrypoint, "build_production_reconciler_from_env", fake_from_env
    )

    with pytest.raises(StopLoop):
        await reconciler_entrypoint.main()

    assert composition_calls == ["composition"]
    assert sentinel.calls == 1


@pytest.mark.asyncio
async def test_startup_fails_closed_without_survey_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing production configuration fails closed, value-free, before the loop starts."""
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    monkeypatch.setenv("GENESYS_CLIENT_SECRET", "synthetic-genesys-client-secret-0123456789")
    monkeypatch.setenv("EMAIL_API_KEY", "synthetic-email-api-key")
    monkeypatch.setenv("SMS_API_KEY", "synthetic-sms-api-key")
    monkeypatch.delenv("SURVEY_BASE_URL", raising=False)

    with pytest.raises(NotificationConfigurationError) as error:
        await reconciler_entrypoint.main()

    assert "synthetic" not in str(error.value)


@pytest.mark.asyncio
async def test_composition_fails_closed_without_survey_base_url(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    with pytest.raises(NotificationConfigurationError) as error:
        build_production_reconciler_from_env(
            settings=Settings(),
            sessions=sessions,
            executions=FakeExecutions(_result(uuid4())),
            genesys=OrderedGenesys([]),
            email=MockNotificationGateway(),
            sms=MockNotificationGateway(),
        )
    assert "synthetic" not in str(error.value)
