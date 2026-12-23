"""Task 5 (hardened): Genesys signed intake — `POST /webhooks/genesys`.

Covers valid and invalid signatures, malformed events, and the pre-side-effect deduplication:
sequential and concurrent retries of the same signed event are acknowledged without creating
additional calls, OIDC states, or SMS deliveries. The ANI only addresses the SMS: on its own it
never authenticates the caller.
"""

import asyncio
import json
from typing import Any
from uuid import UUID

import pytest
from db.models.dda_call_center import Call, CallIdentity, WebhookEvent
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.adapters.mocks import MockNotificationGateway, MockUaePassGateway
from dda_call_center.models import VerifiedIdentity
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    build_dda_app,
    database_url as database_url,
    genesys_body,
    genesys_signature,
    make_client,
    make_settings,
    sessions as sessions,
)

GENESYS_WEBHOOK = "/webhooks/genesys"
CALLBACK = "/auth/uaepass/callback"


def _identity() -> VerifiedIdentity:
    return VerifiedIdentity(
        subject="synthetic-uaepass-subject", full_name="Synthetic Caller"
    )


def _app(
    sessions: async_sessionmaker[AsyncSession], notifications: MockNotificationGateway
):
    return build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=MockUaePassGateway(identity=_identity()),
        notification_gateway=notifications,
    )


async def _counts(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[int, int, int, int]:
    async with sessions() as session:
        calls = await session.scalar(select(func.count()).select_from(Call))
        states = await session.scalar(select(func.count()).select_from(OIDCStateRow))
        dedups = await session.scalar(
            select(func.count())
            .select_from(WebhookEvent)
            .where(WebhookEvent.event == "call_inbound")
        )
        identities = await session.scalar(
            select(func.count()).select_from(CallIdentity)
        )
    return int(calls or 0), int(states or 0), int(dedups or 0), int(identities or 0)


@pytest.mark.asyncio
async def test_valid_signature_creates_the_call_and_texts_the_single_use_link(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body()

    async with make_client(app) as client:
        response = await client.post(
            GENESYS_WEBHOOK,
            content=body,
            headers={"x-genesys-signature": genesys_signature(body)},
        )

    assert response.status_code == 200
    call_id = UUID(response.json()["id"])
    async with sessions() as session:
        call = await session.get(Call, call_id)
    assert call is not None
    assert call.genesys_conversation_id == json.loads(body)["conversation_id"]
    assert call.language == "en"
    calls, states, dedups, identities = await _counts(sessions)
    assert (calls, states, dedups, identities) == (1, 1, 1, 0)

    assert len(notifications.sms_calls) == 1
    message, idempotency_key = notifications.sms_calls[0]
    assert message.to == "+971500000000"
    assert message.language == "en"
    assert message.body.startswith("Your single-use DDA sign-in link: https://")
    assert "https://uaepass.synthetic.invalid/authorize?" in message.body
    assert "state=" in message.body
    assert "code_challenge=" in message.body
    assert idempotency_key == f"uaepass-auth-link-{call_id}"


@pytest.mark.asyncio
async def test_arabic_intake_texts_an_arabic_authentication_link(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body(language="ar")

    async with make_client(app) as client:
        response = await client.post(
            GENESYS_WEBHOOK,
            content=body,
            headers={"x-genesys-signature": genesys_signature(body)},
        )

    assert response.status_code == 200
    assert len(notifications.sms_calls) == 1
    message, idempotency_key = notifications.sms_calls[0]
    assert message.language == "ar"
    assert "رابط تسجيل الدخول لمرة واحدة" in message.body
    assert "هيئة دبي الرقمية" in message.body
    assert "https://uaepass.synthetic.invalid/authorize?" in message.body
    assert "Your single-use DDA sign-in link" not in message.body
    assert idempotency_key == f"uaepass-auth-link-{response.json()['id']}"


@pytest.mark.asyncio
async def test_invalid_signatures_are_rejected_without_processing_the_payload(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)

    async with make_client(app) as client:
        wrong_secret_body = genesys_body()
        wrong_secret = await client.post(
            GENESYS_WEBHOOK,
            content=wrong_secret_body,
            headers={
                "x-genesys-signature": genesys_signature(
                    wrong_secret_body, secret="a-different-synthetic-secret"
                )
            },
        )
        tampered = genesys_body()
        tampered_body = await client.post(
            GENESYS_WEBHOOK,
            content=tampered + b" ",
            headers={"x-genesys-signature": genesys_signature(tampered)},
        )
        missing_header = await client.post(GENESYS_WEBHOOK, content=genesys_body())

    assert wrong_secret.status_code == 401
    assert tampered_body.status_code == 401
    assert missing_header.status_code == 401
    calls, states, dedups, _ = await _counts(sessions)
    assert (calls, states, dedups) == (0, 0, 0)
    assert notifications.sms_calls == []
    async with sessions() as session:
        rejected = await session.scalar(
            select(func.count())
            .select_from(WebhookEvent)
            .where(WebhookEvent.processing_state == "rejected")
        )
    # Each rejection recorded a security event without processing the payload.
    assert rejected == 3


@pytest.mark.asyncio
async def test_malformed_event_with_a_valid_signature_is_rejected(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = b"this is not json"

    async with make_client(app) as client:
        response = await client.post(
            GENESYS_WEBHOOK,
            content=body,
            headers={"x-genesys-signature": genesys_signature(body)},
        )

    assert response.status_code == 400
    calls, states, dedups, _ = await _counts(sessions)
    assert (calls, states, dedups) == (0, 0, 0)
    assert notifications.sms_calls == []


@pytest.mark.asyncio
async def test_a_sequential_retry_creates_no_additional_state_or_sms(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body()
    headers = {"x-genesys-signature": genesys_signature(body)}

    async with make_client(app) as client:
        first = await client.post(GENESYS_WEBHOOK, content=body, headers=headers)
        retry = await client.post(GENESYS_WEBHOOK, content=body, headers=headers)
        third = await client.post(GENESYS_WEBHOOK, content=body, headers=headers)

    assert first.status_code == 200
    assert retry.status_code == 200
    assert third.status_code == 200
    assert retry.json()["id"] == first.json()["id"]
    assert third.json()["id"] == first.json()["id"]
    calls, states, dedups, _ = await _counts(sessions)
    assert (calls, states, dedups) == (1, 1, 1)
    assert len(notifications.sms_calls) == 1


@pytest.mark.asyncio
async def test_concurrent_retries_create_no_additional_state_or_sms(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body()
    headers = {"x-genesys-signature": genesys_signature(body)}

    async with make_client(app) as first_client, make_client(app) as second_client:
        first, second = await asyncio.gather(
            first_client.post(GENESYS_WEBHOOK, content=body, headers=headers),
            second_client.post(GENESYS_WEBHOOK, content=body, headers=headers),
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    calls, states, dedups, _ = await _counts(sessions)
    assert (calls, states, dedups) == (1, 1, 1)
    assert len(notifications.sms_calls) == 1


@pytest.mark.asyncio
async def test_crash_before_joint_commit_rolls_back_call_and_dedup_then_retries(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash after both intake inserts must not leave a call without its dedup claim."""

    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body()
    headers = {"x-genesys-signature": genesys_signature(body)}
    original_execute = AsyncSession.execute
    original_commit = AsyncSession.commit
    crash_pending = True

    async def mark_intake_inserts(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        result = await original_execute(session, statement, *args, **kwargs)
        sql = str(statement)
        if sql.startswith("INSERT INTO calls"):
            setattr(session, "_test_call_inserted", True)
        elif sql.startswith("INSERT INTO webhook_events"):
            setattr(session, "_test_dedup_inserted", True)
        return result

    async def crash_before_joint_commit(session: AsyncSession) -> None:
        nonlocal crash_pending
        if (
            crash_pending
            and getattr(session, "_test_call_inserted", False)
            and getattr(session, "_test_dedup_inserted", False)
        ):
            crash_pending = False
            raise RuntimeError("simulated crash before joint intake commit")
        await original_commit(session)
        setattr(session, "_test_call_inserted", False)
        setattr(session, "_test_dedup_inserted", False)

    monkeypatch.setattr(AsyncSession, "execute", mark_intake_inserts)
    monkeypatch.setattr(AsyncSession, "commit", crash_before_joint_commit)

    with pytest.raises(RuntimeError, match="simulated crash before joint intake commit"):
        async with make_client(app) as client:
            await client.post(GENESYS_WEBHOOK, content=body, headers=headers)

    calls, states, dedups, _ = await _counts(sessions)
    assert (calls, states, dedups) == (0, 0, 0)
    assert notifications.sms_calls == []

    async with make_client(app) as client:
        retry = await client.post(GENESYS_WEBHOOK, content=body, headers=headers)

    assert retry.status_code == 200
    calls, states, dedups, _ = await _counts(sessions)
    assert (calls, states, dedups) == (1, 1, 1)
    assert len(notifications.sms_calls) == 1


@pytest.mark.asyncio
async def test_ani_alone_never_authenticates(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """The ANI addresses the SMS; only a valid OIDC callback can create an identity."""

    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body(ani="+971511111111")

    async with make_client(app) as client:
        intake = await client.post(
            GENESYS_WEBHOOK,
            content=body,
            headers={"x-genesys-signature": genesys_signature(body)},
        )
        assert intake.status_code == 200
        # An attacker who only knows the ANI (and guesses callback values) gets nothing.
        forged = await client.get(
            CALLBACK,
            params={"code": "attacker-code", "state": "attacker-state"},
        )

    assert forged.status_code == 401
    _, _, _, identities = await _counts(sessions)
    assert identities == 0
