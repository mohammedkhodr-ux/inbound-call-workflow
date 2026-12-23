"""Task 10: post-call email/SMS notifications and the feedback survey service.

Runs against disposable Postgres (DDA_TEST_DATABASE_URL) with synthetic identities and in-memory
gateways only: no real email, SMS, or Mistral system is ever reached. All credentials and keys
below are synthetic.
"""

import asyncio
import base64
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from db.models.dda_call_center import CallIdentity
from db.models.dda_call_center import Notification
from db.models.dda_call_center import SurveyResponse as SurveyResponseRow
from dda_call_center import tokens
from dda_call_center.adapters.base import GatewayResponseError, GatewayTimeoutError
from dda_call_center.adapters.mocks import MockNotificationGateway
from dda_call_center.adapters.notifications import (
    NotificationAdapter,
    NotificationConfigurationError,
    NotificationPermanentError,
    NotificationTransientError,
)
from dda_call_center.models import (
    CallSummary,
    DeliveryResult,
    EmailMessage,
    NotificationDispatch,
    SmsMessage,
)
from dda_call_center.services.notifications import (
    DuplicateSurveyResponseError,
    NotificationRepository,
    NotificationService,
    SessionNotificationStore,
    SurveyValidationError,
    build_notification_service,
    send_call_notifications,
    submit_survey,
)
from dda_call_center.templates import email as email_templates
from dda_call_center.templates import resolve_language
from dda_call_center.templates import sms as sms_templates
from dda_call_center.tokens import InvalidTokenError, sign_survey_token, verify_survey_token
from env.dda_call_center import Settings, SettingsError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pg_support import create_call, database_url as database_url, sessions as sessions

SURVEY_KEY = "synthetic-survey-key-with-at-least-32-bytes"
SURVEY_BASE_URL = "https://dda.synthetic.invalid"
SURVEY_URL = f"{SURVEY_BASE_URL}/survey/synthetic-signed-token"
EN_SUMMARY = CallSummary(
    language="en",
    summary="caller: My ticket INC0000001 is now resolved",
    disposition="closed",
    ticket_id="INC0000001",
)
AR_SUMMARY = CallSummary(
    language="ar",
    summary="المتصل: تم حل تذكرتي INC0000001",
    disposition="closed",
    ticket_id="INC0000001",
)


def _survey_exp(token: str) -> int:
    _version, encoded_payload, _signature = token.split(".")
    padded = encoded_payload + "=" * (-len(encoded_payload) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))
    return int(payload["exp"])


def _use_survey_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SURVEY_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")


class FakeNotificationGateway:
    """Synthetic in-memory email/SMS provider with read-back, key dedup, and failure injection.

    The provider deduplicates on the idempotency key, mirroring the gateway contract the spec
    requires. `on_send` runs inside each send so tests can observe the persisted intent state
    before the provider records anything.
    """

    def __init__(self) -> None:
        self.email_calls: list[tuple[EmailMessage, str]] = []
        self.sms_calls: list[tuple[SmsMessage, str]] = []
        self.email_error: Exception | None = None
        self.sms_error: Exception | None = None
        self.on_send: Callable[[], Awaitable[None]] | None = None
        self._email_deliveries: dict[str, DeliveryResult] = {}
        self._sms_deliveries: dict[str, DeliveryResult] = {}
        self._references = 0

    def _record(self, channel: str, key: str, store: dict[str, DeliveryResult]) -> DeliveryResult:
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
        if self.on_send is not None:
            await self.on_send()
        self.email_calls.append((message, idempotency_key))
        if self.email_error is not None:
            raise self.email_error
        return self._record("email", idempotency_key, self._email_deliveries)

    async def send_sms(self, message: SmsMessage, idempotency_key: str) -> DeliveryResult:
        if self.on_send is not None:
            await self.on_send()
        self.sms_calls.append((message, idempotency_key))
        if self.sms_error is not None:
            raise self.sms_error
        return self._record("sms", idempotency_key, self._sms_deliveries)

    async def get_email_delivery(self, idempotency_key: str) -> DeliveryResult | None:
        return self._email_deliveries.get(idempotency_key)

    async def get_sms_delivery(self, idempotency_key: str) -> DeliveryResult | None:
        return self._sms_deliveries.get(idempotency_key)


class CrashOnCompleteStore:
    """Store proxy simulating a crash after provider success but before the DB update commits."""

    def __init__(self, inner: NotificationRepository, crashes: int = 1) -> None:
        self._inner = inner
        self._crashes = crashes

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    async def complete(
        self, call_id: UUID, idempotency_key: str, delivery: DeliveryResult
    ) -> object:
        if self._crashes > 0:
            self._crashes -= 1
            raise RuntimeError("simulated crash before the delivery update committed")
        return await self._inner.complete(call_id, idempotency_key, delivery)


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


async def _notification_rows(
    sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> list[Notification]:
    async with sessions() as session:
        result = await session.scalars(
            select(Notification).where(Notification.call_id == call_id)
        )
        return list(result)


async def _survey_rows(
    sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> list[SurveyResponseRow]:
    async with sessions() as session:
        result = await session.scalars(
            select(SurveyResponseRow).where(SurveyResponseRow.call_id == call_id)
        )
        return list(result)


# --- Localized templates ------------------------------------------------------


def test_email_template_contains_summary_and_survey_link_in_english() -> None:
    subject = email_templates.render_subject("en")
    body = email_templates.render_body("en", EN_SUMMARY, SURVEY_URL)

    assert "Digital Dubai Authority" in subject
    assert EN_SUMMARY.summary in body
    assert SURVEY_URL in body
    assert "Digital Dubai Authority" in body


def test_email_template_contains_summary_and_survey_link_in_arabic() -> None:
    subject = email_templates.render_subject("ar")
    body = email_templates.render_body("ar", AR_SUMMARY, SURVEY_URL)

    assert "هيئة دبي الرقمية" in subject
    assert AR_SUMMARY.summary in body
    assert SURVEY_URL in body
    assert "هيئة دبي الرقمية" in body


def test_sms_template_contains_summary_and_survey_link_in_both_languages() -> None:
    english = sms_templates.render_body("en", EN_SUMMARY, SURVEY_URL)
    arabic = sms_templates.render_body("ar", AR_SUMMARY, SURVEY_URL)

    assert EN_SUMMARY.summary in english
    assert SURVEY_URL in english
    assert AR_SUMMARY.summary in arabic
    assert SURVEY_URL in arabic
    assert "هيئة دبي الرقمية" in arabic
    assert re.search(r"[\u0600-\u06FF]", arabic)


def test_unknown_language_falls_back_to_english() -> None:
    assert resolve_language("ar") == "ar"
    assert resolve_language(" AR ") == "ar"
    assert resolve_language("en") == "en"
    assert resolve_language("fr") == "en"
    assert email_templates.render_subject("fr") == email_templates.render_subject("en")
    assert SURVEY_URL in sms_templates.render_body("fr", EN_SUMMARY, SURVEY_URL)


def test_authentication_sms_template_is_bilingual_and_falls_back_to_english() -> None:
    authentication_url = "https://uaepass.synthetic.invalid/authorize?state=synthetic"

    english = sms_templates.render_authentication_body("en", authentication_url)
    arabic = sms_templates.render_authentication_body("ar", authentication_url)

    assert english == f"Your single-use DDA sign-in link: {authentication_url}"
    assert "رابط تسجيل الدخول لمرة واحدة" in arabic
    assert "هيئة دبي الرقمية" in arabic
    assert authentication_url in arabic
    assert re.search(r"[\u0600-\u06FF]", arabic)
    assert (
        sms_templates.render_authentication_body("fr", authentication_url) == english
    )


# --- Environment-configured adapter -------------------------------------------


def test_adapter_from_settings_requires_configured_keys_value_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    monkeypatch.delenv("EMAIL_API_KEY", raising=False)
    monkeypatch.delenv("SMS_API_KEY", raising=False)

    with pytest.raises(NotificationConfigurationError) as error:
        NotificationAdapter.from_settings(Settings.from_env())

    assert "synthetic" not in str(error.value)


@pytest.mark.asyncio
async def test_adapter_send_without_transport_is_a_value_free_configuration_error() -> None:
    adapter = NotificationAdapter("synthetic-email-key", "synthetic-sms-key")

    with pytest.raises(NotificationConfigurationError) as error:
        await adapter.send_email(
            EmailMessage(to="synthetic@example.invalid", subject="s", body="b", language="en"),
            "synthetic-key",
        )
    assert "synthetic-email-key" not in str(error.value)


class _FakeTransport:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls: list[tuple[object, str]] = []

    async def send_email(self, message: EmailMessage, idempotency_key: str) -> object:
        self.calls.append((message, idempotency_key))
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    async def send_sms(self, message: SmsMessage, idempotency_key: str) -> object:
        self.calls.append((message, idempotency_key))
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


@pytest.mark.asyncio
async def test_adapter_maps_transport_payloads_and_keeps_errors_value_free() -> None:
    transport = _FakeTransport({"state": "sent", "provider_reference": "synthetic-ref-1"})
    adapter = NotificationAdapter(
        "synthetic-email-key",
        "synthetic-sms-key",
        email_transport=transport,
        sms_transport=transport,
    )

    email_result = await adapter.send_email(
        EmailMessage(to="synthetic@example.invalid", subject="s", body="b", language="en"),
        "synthetic-key-1",
    )
    sms_result = await adapter.send_sms(
        SmsMessage(to="+971500000000", body="b", language="en"), "synthetic-key-2"
    )

    assert email_result == DeliveryResult(
        channel="email",
        idempotency_key="synthetic-key-1",
        state="sent",
        provider_reference="synthetic-ref-1",
    )
    assert sms_result.channel == "sms"
    assert sms_result.idempotency_key == "synthetic-key-2"

    secret = "synthetic-transport-secret-value"
    failing = NotificationAdapter(
        "synthetic-email-key",
        "synthetic-sms-key",
        email_transport=_FakeTransport(ValueError(secret)),
        sms_transport=_FakeTransport(ValueError(secret)),
    )
    with pytest.raises(GatewayResponseError) as error:
        await failing.send_email(
            EmailMessage(to="synthetic@example.invalid", subject="s", body="b", language="en"),
            "synthetic-key-3",
        )
    assert secret not in str(error.value)

    permanent = NotificationAdapter(
        "synthetic-email-key",
        "synthetic-sms-key",
        email_transport=_FakeTransport(NotificationPermanentError("rejected")),
        sms_transport=_FakeTransport(NotificationPermanentError("rejected")),
    )
    with pytest.raises(NotificationPermanentError):
        await permanent.send_sms(
            SmsMessage(to="+971500000000", body="b", language="en"), "synthetic-key-4"
        )


# --- Notification delivery ----------------------------------------------------


@pytest.mark.asyncio
async def test_send_call_notifications_delivers_localized_email_and_sms(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    gateway = FakeNotificationGateway()

    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert [result.channel for result in results] == ["email", "sms"]
    assert all(result.state == "sent" for result in results)
    email_key = f"call-notification:{call.id}:email"
    sms_key = f"call-notification:{call.id}:sms"
    assert [result.idempotency_key for result in results] == [email_key, sms_key]

    assert len(gateway.email_calls) == 1
    email_message, email_used_key = gateway.email_calls[0]
    assert email_used_key == email_key
    assert email_message.to == "synthetic@example.invalid"
    assert EN_SUMMARY.summary in email_message.body
    assert SURVEY_URL in email_message.body
    assert "Digital Dubai Authority" in email_message.subject

    assert len(gateway.sms_calls) == 1
    sms_message, sms_used_key = gateway.sms_calls[0]
    assert sms_used_key == sms_key
    assert sms_message.to == "+971500000000"
    assert EN_SUMMARY.summary in sms_message.body
    assert SURVEY_URL in sms_message.body

    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert set(rows) == {"email", "sms"}
    assert rows["email"].idempotency_key == email_key
    assert rows["email"].delivery_state == "sent"
    assert rows["email"].template_version == email_templates.EMAIL_TEMPLATE_VERSION
    assert rows["email"].provider_reference == results[0].provider_reference
    assert rows["email"].delivered_at is not None
    assert rows["sms"].template_version == sms_templates.SMS_TEMPLATE_VERSION
    assert rows["sms"].delivery_state == "sent"


@pytest.mark.asyncio
async def test_send_call_notifications_renders_arabic_content(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    gateway = FakeNotificationGateway()

    async with sessions() as session:
        await send_call_notifications(
            call.id, AR_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    email_message, _ = gateway.email_calls[0]
    sms_message, _ = gateway.sms_calls[0]
    assert "هيئة دبي الرقمية" in email_message.subject
    assert AR_SUMMARY.summary in email_message.body
    assert AR_SUMMARY.summary in sms_message.body
    assert "هيئة دبي الرقمية" in sms_message.body


@pytest.mark.asyncio
async def test_missing_email_and_mobile_record_skipped_channels_without_failing(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)
    gateway = FakeNotificationGateway()

    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert [result.state for result in results] == ["sent", "skipped"]
    assert len(gateway.email_calls) == 1
    assert gateway.sms_calls == []
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["sms"].delivery_state == "skipped"
    assert rows["sms"].idempotency_key == f"call-notification:{call.id}:sms"

    # No verified identity at all: both channels skip and wrap-up still does not fail.
    other = await create_call(sessions)
    async with sessions() as session:
        skipped = await send_call_notifications(
            other.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )
    assert [result.state for result in skipped] == ["skipped", "skipped"]
    assert len(gateway.email_calls) == 1


@pytest.mark.asyncio
async def test_pending_delivery_intent_is_recorded_before_the_provider_send(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)
    gateway = FakeNotificationGateway()
    observed: list[list[str]] = []

    async def observe() -> None:
        rows = await _notification_rows(sessions, call.id)
        observed.append(sorted(row.delivery_state for row in rows))

    gateway.on_send = observe

    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert results[0].state == "sent"
    # At provider-send time the intent existed and was still pending, never delivered.
    assert observed == [["pending"]]


@pytest.mark.asyncio
async def test_retry_after_success_never_resends(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    gateway = FakeNotificationGateway()

    async with sessions() as session:
        first = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )
    async with sessions() as session:
        second = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert first == second
    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1
    assert len(await _notification_rows(sessions, call.id)) == 2


@pytest.mark.asyncio
async def test_transient_failures_retry_with_the_same_key_up_to_the_bound(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)

    always_failing = FakeNotificationGateway()
    always_failing.email_error = NotificationTransientError("provider unavailable")
    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=always_failing, session=session
        )
    assert results[0].state == "failed"
    assert len(always_failing.email_calls) == 3
    keys = {key for _message, key in always_failing.email_calls}
    assert keys == {f"call-notification:{call.id}:email"}
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["email"].delivery_state == "failed"

    # Transient then success: bounded retries with the same key still deliver.
    other = await create_call(sessions)
    await _add_identity(sessions, other.id, email="synthetic@example.invalid", phone=None)
    flaky = FakeNotificationGateway()
    flaky.email_error = GatewayTimeoutError("timeout")
    sends = {"count": 0}

    async def clear_after_two() -> None:
        sends["count"] += 1
        if sends["count"] >= 2:
            flaky.email_error = None

    flaky.on_send = clear_after_two
    async with sessions() as session:
        recovered = await send_call_notifications(
            other.id, EN_SUMMARY, SURVEY_URL, gateway=flaky, session=session
        )
    assert recovered[0].state == "sent"
    assert len(flaky.email_calls) == 2


@pytest.mark.asyncio
async def test_permanent_failures_are_never_retried(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)
    gateway = FakeNotificationGateway()
    gateway.email_error = NotificationPermanentError("mailbox rejected")

    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert results[0].state == "failed"
    assert len(gateway.email_calls) == 1
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["email"].delivery_state == "failed"


@pytest.mark.asyncio
async def test_crash_after_provider_success_before_db_update_does_not_duplicate_send(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    gateway = FakeNotificationGateway()
    email_key = f"call-notification:{call.id}:email"

    # First run: the provider accepts the email, then the process crashes before the
    # delivery update commits. The intent stays pending.
    async with sessions() as session:
        crashing = CrashOnCompleteStore(NotificationRepository(session), crashes=1)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await send_call_notifications(
                call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, store=crashing
            )
    assert len(gateway.email_calls) == 1
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["email"].delivery_state == "pending"
    provider_reference = gateway._email_deliveries[email_key].provider_reference

    # Second run: read-back proves the provider already holds the delivery under our key,
    # so the service reconciles instead of repeating the send.
    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert len(gateway.email_calls) == 1
    email_result = results[0]
    assert email_result.state == "sent"
    assert email_result.provider_reference == provider_reference
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["email"].delivery_state == "sent"
    assert rows["email"].provider_reference == provider_reference
    assert rows["email"].delivered_at is not None
    # The SMS channel never ran in the crashed run, so it delivers exactly once now.
    assert len(gateway.sms_calls) == 1
    assert results[1].state == "sent"


@pytest.mark.asyncio
async def test_uncertain_crash_without_read_back_preserves_pending_for_review(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)
    gateway = FakeNotificationGateway()

    async with sessions() as session:
        crashing = CrashOnCompleteStore(NotificationRepository(session), crashes=1)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await send_call_notifications(
                call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, store=crashing
            )

    # The configured gateway cannot prove prior delivery (no read-back): the intent is
    # preserved for review instead of being blindly repeated.
    send_only = MockNotificationGateway()
    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=send_only, session=session
        )

    assert results[0].state == "pending"
    assert send_only.email_calls == []
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["email"].delivery_state == "pending"
    assert rows["email"].delivered_at is None


@pytest.mark.asyncio
async def test_read_back_proving_no_prior_delivery_allows_send_with_the_same_key(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    call = await create_call(sessions)
    await _add_identity(sessions, call.id, email="synthetic@example.invalid", phone=None)
    email_key = f"call-notification:{call.id}:email"

    # Simulate a crash after the intent was recorded but before any provider send.
    async with sessions() as session:
        record, created = await NotificationRepository(session).ensure_pending(
            call.id, "email", email_key, email_templates.EMAIL_TEMPLATE_VERSION
        )
        assert created is True
        assert record.delivery_state == "pending"

    gateway = FakeNotificationGateway()
    async with sessions() as session:
        results = await send_call_notifications(
            call.id, EN_SUMMARY, SURVEY_URL, gateway=gateway, session=session
        )

    assert results[0].state == "sent"
    assert len(gateway.email_calls) == 1
    assert gateway.email_calls[0][1] == email_key
    rows = {row.channel: row for row in await _notification_rows(sessions, call.id)}
    assert rows["email"].delivery_state == "sent"


# --- Task 9 NotificationDispatch boundary --------------------------------------


@pytest.mark.asyncio
async def test_build_notification_service_dispatches_the_task9_boundary_idempotently(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    await _add_identity(
        sessions, call.id, email="synthetic@example.invalid", phone="+971500000000"
    )
    gateway = FakeNotificationGateway()
    service = build_notification_service(
        Settings(survey_base_url=SURVEY_BASE_URL),
        SessionNotificationStore(sessions),
        gateway,
        gateway,
    )
    dispatch = NotificationDispatch(
        call_id=call.id, summary=EN_SUMMARY, disposition="closed"
    )

    await service.dispatch(dispatch)

    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1
    email_message, _ = gateway.email_calls[0]
    match = re.search(
        rf"{re.escape(SURVEY_BASE_URL)}/survey/([A-Za-z0-9_\-.]+)", email_message.body
    )
    assert match is not None
    token = match.group(1)
    assert verify_survey_token(token) == call.id
    assert SURVEY_KEY not in email_message.body

    # A repeated dispatch (workflow retry) reuses the recorded deliveries: no new sends.
    await service.dispatch(dispatch)
    assert len(gateway.email_calls) == 1
    assert len(gateway.sms_calls) == 1


# --- Production settings wiring -------------------------------------------------


def test_relative_survey_base_url_fails_closed_at_settings_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    with pytest.raises(ValidationError):
        Settings(survey_base_url="/survey")

    monkeypatch.setenv("SURVEY_BASE_URL", "/survey")
    with pytest.raises(SettingsError) as error:
        Settings.from_env()
    assert "survey_base_url" in str(error.value)
    assert "/survey" not in str(error.value)


@pytest.mark.asyncio
async def test_build_notification_service_fails_closed_without_a_survey_base_url(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SURVEY_BASE_URL", raising=False)
    settings = Settings()
    assert settings.survey_base_url is None
    gateway = FakeNotificationGateway()

    with pytest.raises(NotificationConfigurationError) as error:
        build_notification_service(
            settings, SessionNotificationStore(sessions), gateway, gateway
        )
    assert SURVEY_BASE_URL not in str(error.value)


@pytest.mark.asyncio
async def test_build_notification_service_returns_a_task9_dispatcher(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    from dda_call_center.services.wrapup import NotificationDispatcher

    service = build_notification_service(
        Settings(survey_base_url=SURVEY_BASE_URL),
        SessionNotificationStore(sessions),
        MockNotificationGateway(),
        MockNotificationGateway(),
    )

    assert isinstance(service, NotificationService)
    assert isinstance(service, NotificationDispatcher)


# --- Survey submission ---------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_survey_stores_one_response_per_call(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    token = sign_survey_token(call.id)

    async with sessions() as session:
        response = await submit_survey(token, 5, "Great service", session=session)

    assert response.call_id == call.id
    assert response.rating == 5
    assert response.comment == "Great service"
    rows = await _survey_rows(sessions, call.id)
    assert len(rows) == 1
    assert rows[0].rating == 5
    assert rows[0].comment == "Great service"


@pytest.mark.asyncio
async def test_submit_survey_rejects_invalid_tampered_and_expired_tokens(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    token = sign_survey_token(call.id)
    version, payload, signature = token.split(".")
    replacement = "A" if signature[0] != "A" else "B"
    tampered = f"{version}.{payload}.{replacement}{signature[1:]}"

    async with sessions() as session:
        with pytest.raises(InvalidTokenError):
            await submit_survey(tampered, 5, None, session=session)
        with pytest.raises(InvalidTokenError):
            await submit_survey("not-a-token", 5, None, session=session)

        # The exact expiry boundary rejects: at exp the token is already expired.
        expiry = _survey_exp(token)
        monkeypatch.setattr(
            tokens, "_now", lambda: datetime.fromtimestamp(expiry, tz=UTC)
        )
        with pytest.raises(InvalidTokenError):
            await submit_survey(token, 5, None, session=session)

    assert await _survey_rows(sessions, call.id) == []


@pytest.mark.asyncio
async def test_submit_survey_rejects_a_token_for_an_unknown_call(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    token = sign_survey_token(uuid4())

    async with sessions() as session:
        with pytest.raises(InvalidTokenError):
            await submit_survey(token, 5, None, session=session)


@pytest.mark.asyncio
async def test_submit_survey_validates_rating_bounds(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    token = sign_survey_token(call.id)

    async with sessions() as session:
        for bad in (0, 6, -1, True, "3"):
            with pytest.raises(SurveyValidationError):
                await submit_survey(token, bad, None, session=session)  # type: ignore[arg-type]

    assert await _survey_rows(sessions, call.id) == []


@pytest.mark.asyncio
async def test_submit_survey_validates_comment_length_and_plain_text(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    token = sign_survey_token(call.id)
    secret_comment = "synthetic-comment-with-control-\x00-character"

    async with sessions() as session:
        with pytest.raises(SurveyValidationError) as too_long:
            await submit_survey(token, 5, "x" * 2001, session=session)
        assert "x" * 100 not in str(too_long.value)
        with pytest.raises(SurveyValidationError) as control:
            await submit_survey(token, 5, secret_comment, session=session)
        assert secret_comment not in str(control.value)

        # Whitespace-only comments are stored as absent; plain multiline text is kept.
        blank = await submit_survey(token, 4, "   ", session=session)
        assert blank.comment is None

    rows = await _survey_rows(sessions, call.id)
    assert len(rows) == 1
    assert rows[0].rating == 4


@pytest.mark.asyncio
async def test_submit_survey_rejects_duplicates_without_overwriting(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    token = sign_survey_token(call.id)

    async with sessions() as session:
        await submit_survey(token, 5, "first answer", session=session)
        with pytest.raises(DuplicateSurveyResponseError) as error:
            await submit_survey(token, 1, "second answer", session=session)
        assert "second answer" not in str(error.value)

    rows = await _survey_rows(sessions, call.id)
    assert len(rows) == 1
    assert rows[0].rating == 5
    assert rows[0].comment == "first answer"


@pytest.mark.asyncio
async def test_concurrent_submits_have_exactly_one_winner(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call = await create_call(sessions)
    token = sign_survey_token(call.id)

    async def submit(rating: int) -> object:
        async with sessions() as session:
            try:
                return await submit_survey(token, rating, None, session=session)
            except DuplicateSurveyResponseError as error:
                return error

    outcomes = await asyncio.gather(*[submit(rating) for rating in (1, 2, 3, 4, 5)])

    winners = [outcome for outcome in outcomes if not isinstance(outcome, Exception)]
    duplicates = [outcome for outcome in outcomes if isinstance(outcome, Exception)]
    assert len(winners) == 1
    assert len(duplicates) == 4
    rows = await _survey_rows(sessions, call.id)
    assert len(rows) == 1
