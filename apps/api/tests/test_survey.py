"""Task 10: the localized feedback survey routes (`GET`/`POST /survey/{token}`).

Runs against disposable Postgres (DDA_TEST_DATABASE_URL) with synthetic calls and tokens only;
no real email, SMS, or Mistral system is ever reached. All keys below are synthetic.
"""

import base64
import json
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from db.models.dda_call_center import CallIdentity
from db.models.dda_call_center import SurveyResponse as SurveyResponseRow
from dda_call_center import tokens
from dda_call_center.adapters.mocks import MockNotificationGateway
from dda_call_center.db import get_session
from dda_call_center.models import CallCreate, CallSummary
from dda_call_center.repositories import CallRepository
from dda_call_center.services.notifications import send_call_notifications
from dda_call_center.tokens import sign_survey_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    database_url as database_url,
    make_client,
    make_settings,
    sessions as sessions,
)

SURVEY_KEY = "synthetic-survey-key-with-at-least-32-bytes"
SURVEY_BASE_URL = "https://dda.synthetic.invalid"


def _use_survey_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SURVEY_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")


def _survey_exp(token: str) -> int:
    _version, encoded_payload, _signature = token.split(".")
    padded = encoded_payload + "=" * (-len(encoded_payload) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))
    return int(payload["exp"])


def _app(sessions: async_sessionmaker[AsyncSession]):
    # Imported lazily after apps/api/tests/conftest.py disables telemetry.
    from api.dda import create_app

    app = create_app(make_settings())

    async def override_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    return app


async def _create_call(
    sessions: async_sessionmaker[AsyncSession], *, language: str = "en"
) -> UUID:
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-{uuid4().hex}",
                language=language,
                state="ended",
            )
        )
        return call.id


async def _survey_rows(
    sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> list[SurveyResponseRow]:
    async with sessions() as session:
        result = await session.scalars(
            select(SurveyResponseRow).where(SurveyResponseRow.call_id == call_id)
        )
        return list(result)


def _tamper(token: str) -> str:
    version, payload, signature = token.split(".")
    replacement = "A" if signature[0] != "A" else "B"
    return f"{version}.{payload}.{replacement}{signature[1:]}"


@pytest.mark.asyncio
async def test_get_survey_renders_a_localized_english_form(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions, language="en")
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await client.get(f"/survey/{token}")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert 'lang="en"' in body
    assert "<form" in body
    assert 'name="rating"' in body
    assert 'name="comment"' in body
    assert f"/survey/{token}" in body
    assert SURVEY_KEY not in body


@pytest.mark.asyncio
async def test_get_survey_renders_a_localized_arabic_form(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions, language="ar")
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await client.get(f"/survey/{token}")

    assert response.status_code == 200
    body = response.text
    assert 'lang="ar"' in body
    assert 'dir="rtl"' in body
    assert "هيئة دبي الرقمية" in body
    assert SURVEY_KEY not in body


@pytest.mark.asyncio
async def test_get_survey_rejects_invalid_tampered_expired_and_unknown_call_tokens(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions)
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        assert (await client.get("/survey/not-a-token")).status_code == 403
        assert (await client.get(f"/survey/{_tamper(token)}")).status_code == 403
        # A correctly signed token for a call that does not exist reveals nothing.
        unknown = sign_survey_token(uuid4())
        assert (await client.get(f"/survey/{unknown}")).status_code == 403

        # The exact expiry boundary rejects: at exp the token is already expired.
        expiry = _survey_exp(token)
        monkeypatch.setattr(
            tokens, "_now", lambda: datetime.fromtimestamp(expiry, tz=UTC)
        )
        assert (await client.get(f"/survey/{token}")).status_code == 403


@pytest.mark.asyncio
async def test_post_survey_stores_the_response_and_answers_a_localized_thank_you(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions, language="ar")
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await client.post(
            f"/survey/{token}", data={"rating": "5", "comment": "خدمة ممتازة"}
        )

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "هيئة دبي الرقمية" in response.text
    assert SURVEY_KEY not in response.text
    rows = await _survey_rows(sessions, call_id)
    assert len(rows) == 1
    assert rows[0].rating == 5
    assert rows[0].comment == "خدمة ممتازة"


@pytest.mark.asyncio
async def test_post_survey_rejects_invalid_and_expired_tokens_with_403(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions)
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        tampered = await client.post(
            f"/survey/{_tamper(token)}", data={"rating": "5"}
        )
        assert tampered.status_code == 403

        expiry = _survey_exp(token)
        monkeypatch.setattr(
            tokens, "_now", lambda: datetime.fromtimestamp(expiry, tz=UTC)
        )
        expired = await client.post(f"/survey/{token}", data={"rating": "5"})
        assert expired.status_code == 403

    assert await _survey_rows(sessions, call_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rating", ["0", "6", "-1", "abc", "5.5"])
async def test_post_survey_rejects_out_of_range_and_malformed_ratings_with_400(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    rating: str,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions)
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await client.post(f"/survey/{token}", data={"rating": rating})

    assert response.status_code == 400
    assert await _survey_rows(sessions, call_id) == []


@pytest.mark.asyncio
async def test_post_survey_rejects_an_overlong_comment_with_400(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions)
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        response = await client.post(
            f"/survey/{token}", data={"rating": "5", "comment": "x" * 2001}
        )

    assert response.status_code == 400
    assert await _survey_rows(sessions, call_id) == []


@pytest.mark.asyncio
async def test_post_survey_rejects_a_duplicate_with_409_without_overwriting(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions)
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        first = await client.post(
            f"/survey/{token}", data={"rating": "5", "comment": "first answer"}
        )
        second = await client.post(
            f"/survey/{token}", data={"rating": "1", "comment": "second answer"}
        )

    assert first.status_code == 200
    assert second.status_code == 409
    rows = await _survey_rows(sessions, call_id)
    assert len(rows) == 1
    assert rows[0].rating == 5
    assert rows[0].comment == "first answer"


def test_the_dda_group_registers_the_survey_route_module() -> None:
    """The group declares the survey module; the file router mounts it at /survey/{token}."""

    from api.routers import dda

    assert "survey" in dda.ROUTE_MODULES


@pytest.mark.asyncio
async def test_get_and_post_survey_serve_the_localized_page_rather_than_404(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions, language="ar")
    token = sign_survey_token(call_id)
    app = _app(sessions)

    async with make_client(app) as client:
        get_response = await client.get(f"/survey/{token}")
        post_response = await client.post(f"/survey/{token}", data={"rating": "4"})

    assert get_response.status_code == 200
    assert 'dir="rtl"' in get_response.text
    assert post_response.status_code == 200
    assert "هيئة دبي الرقمية" in post_response.text


@pytest.mark.asyncio
async def test_the_signed_link_embedded_in_a_notification_resolves_through_the_registered_route(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_survey_key(monkeypatch)
    call_id = await _create_call(sessions, language="en")
    async with sessions() as session:
        session.add(
            CallIdentity(
                call_id=call_id,
                subject="synthetic-uaepass-subject",
                email="synthetic@example.invalid",
            )
        )
        await session.commit()
    token = sign_survey_token(call_id)
    survey_url = f"{SURVEY_BASE_URL}/survey/{token}"
    gateway = MockNotificationGateway()
    summary = CallSummary(
        language="en",
        summary="caller: my ticket is resolved",
        disposition="closed",
    )

    async with sessions() as session:
        results = await send_call_notifications(
            call_id, summary, survey_url, gateway=gateway, session=session
        )

    assert results[0].state == "sent"
    assert len(gateway.email_calls) == 1
    body = gateway.email_calls[0][0].body
    assert survey_url in body
    path = urlsplit(survey_url).path

    app = _app(sessions)
    async with make_client(app) as client:
        get_response = await client.get(path)
        post_response = await client.post(path, data={"rating": "5"})

    # The link embedded in the notification resolves through the real app router.
    assert get_response.status_code == 200
    assert 'lang="en"' in get_response.text
    assert "<form" in get_response.text
    assert post_response.status_code == 200
    rows = await _survey_rows(sessions, call_id)
    assert len(rows) == 1
    assert rows[0].rating == 5
