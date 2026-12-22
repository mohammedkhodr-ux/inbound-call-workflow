"""Task 5: Genesys signed intake — `POST /webhooks/genesys`.

Covers valid and invalid signatures, malformed events, webhook retries, and that the ANI only
addresses the SMS: on its own it never authenticates the caller.
"""

import json
from uuid import UUID

import pytest
from db.models.dda_call_center import Call, CallIdentity, WebhookEvent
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
        uaepass_gateway=MockUaePassGateway(_identity()),
        notification_gateway=notifications,
    )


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
        identity_count = await session.scalar(
            select(func.count()).select_from(CallIdentity)
        )
    assert call is not None
    assert call.genesys_conversation_id == json.loads(body)["conversation_id"]
    assert call.language == "en"
    # The ANI alone has not authenticated anyone: no identity exists yet.
    assert identity_count == 0

    assert len(notifications.sms_calls) == 1
    message, idempotency_key = notifications.sms_calls[0]
    assert message.to == "+971500000000"
    assert message.language == "en"
    assert "https://uaepass.synthetic.invalid/authorize?" in message.body
    assert "state=" in message.body
    assert "code_challenge=" in message.body
    assert idempotency_key == f"uaepass-auth-link-{call_id}"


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
    async with sessions() as session:
        call_count = await session.scalar(select(func.count()).select_from(Call))
        rejected = await session.scalar(
            select(func.count())
            .select_from(WebhookEvent)
            .where(WebhookEvent.processing_state == "rejected")
        )
    assert call_count == 0
    assert notifications.sms_calls == []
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
    async with sessions() as session:
        call_count = await session.scalar(select(func.count()).select_from(Call))
    assert call_count == 0
    assert notifications.sms_calls == []


@pytest.mark.asyncio
async def test_a_retried_webhook_returns_the_same_call(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = _app(sessions, notifications)
    body = genesys_body()
    headers = {"x-genesys-signature": genesys_signature(body)}

    async with make_client(app) as client:
        first = await client.post(GENESYS_WEBHOOK, content=body, headers=headers)
        retry = await client.post(GENESYS_WEBHOOK, content=body, headers=headers)

    assert first.status_code == 200
    assert retry.status_code == 200
    assert retry.json()["id"] == first.json()["id"]
    async with sessions() as session:
        call_count = await session.scalar(select(func.count()).select_from(Call))
    assert call_count == 1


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
            params={
                "code": "attacker-code",
                "state": "attacker-state",
                "nonce": "attacker-nonce",
                "code_verifier": "x" * 43,
                "redirect_uri": "https://attacker.invalid/callback",
            },
        )

    assert forged.status_code == 401
    async with sessions() as session:
        identity_count = await session.scalar(
            select(func.count()).select_from(CallIdentity)
        )
    assert identity_count == 0
