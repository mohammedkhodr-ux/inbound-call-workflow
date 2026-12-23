"""Post-call email/SMS notifications and the feedback survey (plan task 10).

`send_call_notifications` delivers the grounded call summary and the signed, expiring survey
link over email and SMS through the Task 4 `NotificationGateway`, and `submit_survey` stores one
feedback response per call behind the Task 3 signed token. `NotificationService` implements the
Task 9 `NotificationDispatcher` boundary, so later workflow/reconciler calls share this exact
idempotent behavior.

Delivery safety model:

- Every channel uses a stable per-call/per-channel idempotency key
  (`call-notification:<call_id>:<channel>`); retries always reuse it, and the provider
  deduplicates on it.
- A pending delivery intent is committed before any provider send. A delivered, skipped, or
  failed record is terminal: later invocations return it without resending or overwriting.
- Transient gateway failures are retried with the same key up to a bounded attempt count;
  permanent rejections (`NotificationPermanentError`, e.g. a 4xx) are never retried. Exhausted or
  permanent failures are recorded as `failed` without failing wrap-up, and a missing email or
  mobile record is recorded as `skipped`.
- After an uncertain crash (a pre-existing pending intent), the service never repeats a send
  blindly: it re-reads provider state through `NotificationReadBack` when the gateway supports
  it and reconciles. **Integration prerequisite (spec sections 7 and 10):** when the provider
  cannot prove prior delivery — no read-back, or an inconclusive one — the intent is preserved
  as `pending` for human review instead of being resent. The real email/SMS gateway
  specifications must therefore confirm read-back by idempotency key before automated retry is
  enabled in a deployment.

All errors are value-free: no credential, address, token, or message content appears in an
error message, and nothing here logs message bodies or URLs.
"""

import unicodedata
from datetime import UTC, datetime
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from db import get_session_maker, metadata
from db.models.dda_call_center import Call
from db.models.dda_call_center import Notification
from db.models.dda_call_center import SurveyResponse as SurveyResponseRow
from dda_call_center.adapters.base import (
    GatewayError,
    GatewayResponseError,
    NotificationGateway,
)
from dda_call_center.adapters.notifications import (
    NotificationAdapter,
    NotificationConfigurationError,
    NotificationPermanentError,
    NotificationReadBack,
)
from dda_call_center.models import (
    DTO,
    CallSummary,
    DeliveryResult,
    EmailMessage,
    NotificationDispatch,
    NotificationRecord,
    SmsMessage,
    VerifiedIdentity,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.wrapup import NotificationDispatcher
from dda_call_center.templates import email as email_templates
from dda_call_center.templates import resolve_language
from dda_call_center.templates import sms as sms_templates
from dda_call_center.tokens import InvalidTokenError, sign_survey_token, verify_survey_token
from env.dda_call_center import Settings, require_absolute_uri
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_EMAIL = "email"
_SMS = "sms"
_PENDING = "pending"
_SKIPPED = "skipped"
_FAILED = "failed"
_DELIVERED_STATES = frozenset({"sent", "delivered", "completed"})
"""Channels every call notification covers, in dispatch order."""

NOTIFICATION_CHANNELS: tuple[str, ...] = (_EMAIL, _SMS)
"""Delivery states that are final: recorded, never resent, never overwritten."""

TERMINAL_DELIVERY_STATES = _DELIVERED_STATES | {_SKIPPED, _FAILED}
_DEFAULT_MAX_ATTEMPTS = 3
_MAX_COMMENT_LENGTH = 2000
_ALLOWED_CONTROL_CHARACTERS = frozenset("\t\n\r")


class SurveyResponse(DTO):
    """One caller's feedback; the unique per-call row is inserted atomically."""

    call_id: UUID
    rating: int = Field(ge=1, le=5)
    comment: str | None = None
    submitted_at: datetime


class SurveyValidationError(ValueError):
    """The survey input is invalid; the message never echoes the submitted value."""


class DuplicateSurveyResponseError(ValueError):
    """The call already has a response; the stored answer is never overwritten."""


def notification_key(call_id: UUID, channel: str) -> str:
    """The stable per-call/per-channel idempotency key every retry reuses."""

    return f"call-notification:{call_id}:{channel}"


def _notification_record(row: Notification) -> NotificationRecord:
    return NotificationRecord(
        call_id=row.call_id,
        channel=row.channel,
        template_version=row.template_version,
        idempotency_key=row.idempotency_key,
        delivery_state=row.delivery_state,
        provider_reference=row.provider_reference,
        created_at=row.created_at,
        updated_at=row.updated_at,
        delivered_at=row.delivered_at,
    )


def _survey_response(row: SurveyResponseRow) -> SurveyResponse:
    return SurveyResponse(
        call_id=row.call_id,
        rating=row.rating,
        comment=row.comment,
        submitted_at=row.submitted_at,
    )


class NotificationStore(Protocol):
    """The persistence boundary for delivery intents; tests can proxy it to simulate crashes."""

    async def get_identity(self, call_id: UUID) -> VerifiedIdentity | None: ...

    async def get_by_key(
        self, call_id: UUID, idempotency_key: str
    ) -> NotificationRecord | None: ...

    async def ensure_pending(
        self, call_id: UUID, channel: str, idempotency_key: str, template_version: str
    ) -> tuple[NotificationRecord, bool]: ...

    async def record_skipped(
        self, call_id: UUID, channel: str, idempotency_key: str, template_version: str
    ) -> NotificationRecord: ...

    async def complete(
        self, call_id: UUID, idempotency_key: str, delivery: DeliveryResult
    ) -> NotificationRecord: ...


class NotificationRepository:
    """Postgres delivery-intent store on the spec's `notifications` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._calls = CallRepository(session)

    async def get_identity(self, call_id: UUID) -> VerifiedIdentity | None:
        return await self._calls.get_identity(call_id)

    async def get_by_key(
        self, call_id: UUID, idempotency_key: str
    ) -> NotificationRecord | None:
        columns = metadata.tables["notifications"].c
        result = await self._session.execute(
            select(Notification).where(
                columns.call_id == call_id,
                columns.idempotency_key == idempotency_key,
            )
        )
        row = result.scalar_one_or_none()
        return _notification_record(row) if row is not None else None

    async def ensure_pending(
        self, call_id: UUID, channel: str, idempotency_key: str, template_version: str
    ) -> tuple[NotificationRecord, bool]:
        """Commit the pending intent before any send; report whether this call created it."""

        now = datetime.now(UTC)
        inserted = cast(
            CursorResult[Any],
            await self._session.execute(
                insert(Notification)
                .values(
                    id=uuid4(),
                    call_id=call_id,
                    channel=channel,
                    template_version=template_version,
                    idempotency_key=idempotency_key,
                    delivery_state=_PENDING,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            ),
        )
        await self._session.commit()
        record = await self.get_by_key(call_id, idempotency_key)
        if record is None:
            raise RuntimeError("notification intent could not be persisted")
        return record, inserted.rowcount == 1

    async def record_skipped(
        self, call_id: UUID, channel: str, idempotency_key: str, template_version: str
    ) -> NotificationRecord:
        """Record a missing channel as skipped; an existing intent is never overwritten."""

        existing = await self.get_by_key(call_id, idempotency_key)
        if existing is not None:
            return existing
        now = datetime.now(UTC)
        await self._session.execute(
            insert(Notification)
            .values(
                id=uuid4(),
                call_id=call_id,
                channel=channel,
                template_version=template_version,
                idempotency_key=idempotency_key,
                delivery_state=_SKIPPED,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
        await self._session.commit()
        record = await self.get_by_key(call_id, idempotency_key)
        if record is None:
            raise RuntimeError("notification intent could not be persisted")
        return record

    async def complete(
        self, call_id: UUID, idempotency_key: str, delivery: DeliveryResult
    ) -> NotificationRecord:
        """Record the delivery outcome; only delivered states set `delivered_at`."""

        if delivery.idempotency_key != idempotency_key:
            raise ValueError("delivery does not match the notification intent")
        columns = metadata.tables["notifications"].c
        result = await self._session.execute(
            select(Notification).where(
                columns.call_id == call_id,
                columns.idempotency_key == idempotency_key,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise LookupError("notification intent not found")
        now = datetime.now(UTC)
        row.delivery_state = delivery.state
        row.provider_reference = delivery.provider_reference
        row.delivered_at = now if delivery.state in _DELIVERED_STATES else None
        row.updated_at = now
        await self._session.commit()
        return _notification_record(row)


class SessionNotificationStore:
    """Production :class:`NotificationStore`: every operation runs in its own session.

    A service built on this store can live for the process lifetime — the long-running
    reconciler never holds a session between operations and never accumulates session state.
    """

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get_identity(self, call_id: UUID) -> VerifiedIdentity | None:
        async with self._sessions() as session:
            return await NotificationRepository(session).get_identity(call_id)

    async def get_by_key(
        self, call_id: UUID, idempotency_key: str
    ) -> NotificationRecord | None:
        async with self._sessions() as session:
            return await NotificationRepository(session).get_by_key(
                call_id, idempotency_key
            )

    async def ensure_pending(
        self, call_id: UUID, channel: str, idempotency_key: str, template_version: str
    ) -> tuple[NotificationRecord, bool]:
        async with self._sessions() as session:
            return await NotificationRepository(session).ensure_pending(
                call_id, channel, idempotency_key, template_version
            )

    async def record_skipped(
        self, call_id: UUID, channel: str, idempotency_key: str, template_version: str
    ) -> NotificationRecord:
        async with self._sessions() as session:
            return await NotificationRepository(session).record_skipped(
                call_id, channel, idempotency_key, template_version
            )

    async def complete(
        self, call_id: UUID, idempotency_key: str, delivery: DeliveryResult
    ) -> NotificationRecord:
        async with self._sessions() as session:
            return await NotificationRepository(session).complete(
                call_id, idempotency_key, delivery
            )


class SurveyRepository:
    """Postgres survey store; the unique per-call row decides concurrent winners atomically."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_call(self, call_id: UUID) -> SurveyResponse | None:
        columns = metadata.tables["survey_responses"].c
        result = await self._session.execute(
            select(SurveyResponseRow).where(columns.call_id == call_id)
        )
        row = result.scalar_one_or_none()
        return _survey_response(row) if row is not None else None

    async def submit(
        self, call_id: UUID, rating: int, comment: str | None
    ) -> tuple[SurveyResponse, bool]:
        now = datetime.now(UTC)
        inserted = cast(
            CursorResult[Any],
            await self._session.execute(
                insert(SurveyResponseRow)
                .values(
                    id=uuid4(),
                    call_id=call_id,
                    rating=rating,
                    comment=comment,
                    submitted_at=now,
                )
                .on_conflict_do_nothing(index_elements=["call_id"])
            ),
        )
        await self._session.commit()
        if inserted.rowcount == 1:
            return (
                SurveyResponse(
                    call_id=call_id, rating=rating, comment=comment, submitted_at=now
                ),
                True,
            )
        existing = await self.get_by_call(call_id)
        if existing is None:
            raise RuntimeError("survey response conflict without a stored row")
        return existing, False


def _template_version(channel: str) -> str:
    if channel == _EMAIL:
        return email_templates.EMAIL_TEMPLATE_VERSION
    return sms_templates.SMS_TEMPLATE_VERSION


def _address(identity: VerifiedIdentity | None, channel: str) -> str | None:
    if identity is None:
        return None
    return identity.email if channel == _EMAIL else identity.phone_number


def _recorded_result(
    channel: str, idempotency_key: str, record: NotificationRecord
) -> DeliveryResult:
    return DeliveryResult(
        channel=channel,
        idempotency_key=idempotency_key,
        state=record.delivery_state,
        provider_reference=record.provider_reference,
    )


def _render_message(
    channel: str, address: str, summary: CallSummary, survey_url: str
) -> EmailMessage | SmsMessage:
    language = resolve_language(summary.language)
    if channel == _EMAIL:
        return EmailMessage(
            to=address,
            subject=email_templates.render_subject(language),
            body=email_templates.render_body(language, summary, survey_url),
            language=language,
        )
    return SmsMessage(
        to=address,
        body=sms_templates.render_body(language, summary, survey_url),
        language=language,
    )


async def _send_once(
    gateway: NotificationGateway,
    message: EmailMessage | SmsMessage,
    idempotency_key: str,
) -> DeliveryResult:
    if isinstance(message, EmailMessage):
        return await gateway.send_email(message, idempotency_key)
    return await gateway.send_sms(message, idempotency_key)


async def _deliver(
    call_id: UUID,
    channel: str,
    idempotency_key: str,
    address: str,
    summary: CallSummary,
    survey_url: str,
    gateway: NotificationGateway,
    store: NotificationStore,
    max_attempts: int,
) -> DeliveryResult:
    """Send with bounded transient retries on the same key, then record the outcome."""

    message = _render_message(channel, address, summary, survey_url)
    delivery: DeliveryResult | None = None
    for attempt in range(max_attempts):
        try:
            delivery = await _send_once(gateway, message, idempotency_key)
            break
        except NotificationPermanentError:
            # A permanent rejection (4xx) is never retried.
            delivery = DeliveryResult(
                channel=channel,
                idempotency_key=idempotency_key,
                state=_FAILED,
                provider_reference=None,
            )
            break
        except GatewayError:
            if attempt + 1 >= max_attempts:
                delivery = DeliveryResult(
                    channel=channel,
                    idempotency_key=idempotency_key,
                    state=_FAILED,
                    provider_reference=None,
                )
    if delivery is None:
        raise RuntimeError("notification delivery finished without an outcome")
    await store.complete(call_id, idempotency_key, delivery)
    return delivery


class _Preserve:
    """Sentinel: the provider cannot prove prior delivery; keep the intent for review."""


_PRESERVE = _Preserve()


async def _reconcile_pending(
    gateway: NotificationGateway, channel: str, idempotency_key: str
) -> DeliveryResult | None | _Preserve:
    """Re-read provider state before any repeat send of a pre-existing pending intent.

    Returns the provider's recorded delivery, `None` when the provider proves no prior delivery
    exists (safe to send with the same key), or `_PRESERVE` when nothing is proven — no read-back
    support or a failed read — in which case the intent stays pending for human review.
    """

    if not isinstance(gateway, NotificationReadBack):
        return _PRESERVE
    try:
        if channel == _EMAIL:
            return await gateway.get_email_delivery(idempotency_key)
        return await gateway.get_sms_delivery(idempotency_key)
    except GatewayError:
        return _PRESERVE


async def _send_channel(
    call_id: UUID,
    channel: str,
    summary: CallSummary,
    survey_url: str,
    identity: VerifiedIdentity | None,
    gateway: NotificationGateway,
    store: NotificationStore,
    max_attempts: int,
) -> DeliveryResult:
    idempotency_key = notification_key(call_id, channel)
    existing = await store.get_by_key(call_id, idempotency_key)
    if existing is not None and existing.delivery_state in TERMINAL_DELIVERY_STATES:
        # Delivered, skipped, or failed: the recorded outcome stands; never resend or overwrite.
        return _recorded_result(channel, idempotency_key, existing)

    address = _address(identity, channel)
    if address is None:
        if existing is None:
            await store.record_skipped(
                call_id, channel, idempotency_key, _template_version(channel)
            )
            return DeliveryResult(
                channel=channel,
                idempotency_key=idempotency_key,
                state=_SKIPPED,
                provider_reference=None,
            )
        # Unreachable in practice (intents are only created with an address and verified
        # identities are immutable): preserve the intent rather than overwriting it.
        return _recorded_result(channel, idempotency_key, existing)

    if existing is None:
        record, created = await store.ensure_pending(
            call_id, channel, idempotency_key, _template_version(channel)
        )
        if created:
            # A fresh intent: no previous attempt can have reached the provider.
            return await _deliver(
                call_id,
                channel,
                idempotency_key,
                address,
                summary,
                survey_url,
                gateway,
                store,
                max_attempts,
            )
        existing = record
        if existing.delivery_state in TERMINAL_DELIVERY_STATES:
            return _recorded_result(channel, idempotency_key, existing)

    # A pre-existing pending intent means a previous attempt may already have reached the
    # provider. Reconcile through read-back before any repeat send.
    reconciled = await _reconcile_pending(gateway, channel, idempotency_key)
    if isinstance(reconciled, _Preserve):
        return DeliveryResult(
            channel=channel,
            idempotency_key=idempotency_key,
            state=_PENDING,
            provider_reference=None,
        )
    if reconciled is not None:
        await store.complete(call_id, idempotency_key, reconciled)
        return reconciled
    return await _deliver(
        call_id,
        channel,
        idempotency_key,
        address,
        summary,
        survey_url,
        gateway,
        store,
        max_attempts,
    )


async def _send_call_notifications(
    call_id: UUID,
    summary: CallSummary,
    survey_url: str,
    gateway: NotificationGateway,
    store: NotificationStore,
    max_attempts: int,
) -> list[DeliveryResult]:
    identity = await store.get_identity(call_id)
    results: list[DeliveryResult] = []
    for channel in (_EMAIL, _SMS):
        results.append(
            await _send_channel(
                call_id,
                channel,
                summary,
                survey_url,
                identity,
                gateway,
                store,
                max_attempts,
            )
        )
    return results


def _default_gateway() -> NotificationGateway:
    return NotificationAdapter.from_settings(Settings.from_env())


async def send_call_notifications(
    call_id: UUID,
    summary: CallSummary,
    survey_url: str,
    *,
    gateway: NotificationGateway | None = None,
    store: NotificationStore | None = None,
    session: AsyncSession | None = None,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
) -> list[DeliveryResult]:
    """Deliver the summary and survey link over email and SMS, recording every outcome.

    Missing email or mobile records are recorded as `skipped` and delivery failures as `failed`;
    neither raises, so wrap-up never fails over a notification channel. `gateway` defaults to the
    environment-configured adapter; `store`/`session` inject persistence for tests and workers.
    """

    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    selected_gateway = gateway if gateway is not None else _default_gateway()
    if store is not None:
        return await _send_call_notifications(
            call_id, summary, survey_url, selected_gateway, store, max_attempts
        )
    if session is not None:
        return await _send_call_notifications(
            call_id,
            summary,
            survey_url,
            selected_gateway,
            NotificationRepository(session),
            max_attempts,
        )
    async with get_session_maker()() as owned:
        return await _send_call_notifications(
            call_id,
            summary,
            survey_url,
            selected_gateway,
            NotificationRepository(owned),
            max_attempts,
        )


def _validate_rating(rating: int) -> None:
    if type(rating) is not int or not 1 <= rating <= 5:
        raise SurveyValidationError("rating must be an integer between 1 and 5")


def _normalize_comment(comment: str | None) -> str | None:
    if comment is None:
        return None
    stripped = comment.strip()
    if not stripped:
        return None
    if len(stripped) > _MAX_COMMENT_LENGTH:
        raise SurveyValidationError("comment is too long")
    if any(
        unicodedata.category(character) == "Cc"
        and character not in _ALLOWED_CONTROL_CHARACTERS
        for character in stripped
    ):
        raise SurveyValidationError("comment must be plain text")
    return stripped


async def _submit_survey(
    call_id: UUID, rating: int, comment: str | None, session: AsyncSession
) -> SurveyResponse:
    if await session.get(Call, call_id) is None:
        # A signed token for a call that does not exist reveals nothing about either.
        raise InvalidTokenError("invalid or expired survey token")
    repository = SurveyRepository(session)
    if await repository.get_by_call(call_id) is not None:
        raise DuplicateSurveyResponseError(
            "a survey response already exists for this call"
        )
    response, created = await repository.submit(call_id, rating, comment)
    if not created:
        raise DuplicateSurveyResponseError(
            "a survey response already exists for this call"
        )
    return response


async def submit_survey(
    token: str,
    rating: int,
    comment: str | None,
    *,
    session: AsyncSession | None = None,
) -> SurveyResponse:
    """Verify the signed expiring token, validate the input, and store one response per call.

    Invalid or expired tokens raise `InvalidTokenError`; out-of-range ratings and malformed
    comments raise `SurveyValidationError`; a second response for the same call raises
    `DuplicateSurveyResponseError` without overwriting the stored answer. The insert itself is
    atomic on the unique per-call row, so concurrent submissions have exactly one winner.
    """

    call_id = verify_survey_token(token)
    _validate_rating(rating)
    normalized = _normalize_comment(comment)
    if session is not None:
        return await _submit_survey(call_id, rating, normalized, session)
    async with get_session_maker()() as owned:
        return await _submit_survey(call_id, rating, normalized, owned)


class _ChannelGateways:
    """Routes each channel to its own gateway when email and SMS use different providers.

    Read-back delegates per channel; a channel whose gateway cannot prove prior delivery raises
    a value-free :class:`GatewayError`, which the service treats as preserve-for-review.
    """

    def __init__(self, email: NotificationGateway, sms: NotificationGateway) -> None:
        self._email = email
        self._sms = sms

    async def send_email(
        self, message: EmailMessage, idempotency_key: str
    ) -> DeliveryResult:
        return await self._email.send_email(message, idempotency_key)

    async def send_sms(self, message: SmsMessage, idempotency_key: str) -> DeliveryResult:
        return await self._sms.send_sms(message, idempotency_key)

    async def get_email_delivery(self, idempotency_key: str) -> DeliveryResult | None:
        read_back = getattr(self._email, "get_email_delivery", None)
        if read_back is None:
            raise GatewayResponseError("email delivery read-back is not supported")
        return await read_back(idempotency_key)

    async def get_sms_delivery(self, idempotency_key: str) -> DeliveryResult | None:
        read_back = getattr(self._sms, "get_sms_delivery", None)
        if read_back is None:
            raise GatewayResponseError("SMS delivery read-back is not supported")
        return await read_back(idempotency_key)


class NotificationService:
    """Task 10 implementation of the Task 9 `NotificationDispatcher` boundary.

    Later workflow or reconciler calls hand over the `NotificationDispatch` returned by wrap-up,
    and every channel goes through the same idempotent `send_call_notifications` path. The survey
    URL is the configured absolute base URL plus a freshly signed, expiring token; it carries no
    credentials or PII. The store boundary lets the service run on a single session (tests) or on
    per-operation sessions (:class:`SessionNotificationStore`, production).
    """

    def __init__(
        self,
        store: NotificationStore,
        *,
        gateway: NotificationGateway,
        survey_base_url: str,
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._store = store
        self._gateway = gateway
        self._survey_base_url = require_absolute_uri(survey_base_url).rstrip("/")
        self._max_attempts = max_attempts

    async def dispatch(self, notification: NotificationDispatch) -> None:
        survey_url = (
            f"{self._survey_base_url}/survey/"
            f"{sign_survey_token(notification.call_id)}"
        )
        await send_call_notifications(
            notification.call_id,
            notification.summary,
            survey_url,
            gateway=self._gateway,
            store=self._store,
            max_attempts=self._max_attempts,
        )


def build_notification_service(
    settings: Settings,
    store: NotificationStore,
    email: NotificationGateway,
    sms: NotificationGateway,
) -> NotificationService:
    """Compose the production notification service; fails closed on missing configuration.

    `settings.survey_base_url` must be the absolute production base URL (validated at settings
    parse and again here): an unset value raises a value-free configuration error rather than
    emitting a broken survey link. When email and SMS use different providers, each channel is
    routed to its own gateway.
    """

    base_url = settings.survey_base_url
    if base_url is None:
        raise NotificationConfigurationError("survey base URL is not configured")
    gateway = email if email is sms else _ChannelGateways(email, sms)
    return NotificationService(store, gateway=gateway, survey_base_url=base_url)


def _implements_task9_dispatcher(service: NotificationService) -> NotificationDispatcher:
    """Compile-time pin: mypy rejects this unless the service fits the Task 9 protocol."""

    return service
