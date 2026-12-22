import asyncio
import base64
import hashlib
import json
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
from db.models.dda_call_center import CallContextToken
from db.models.dda_call_center import CallSession as CallSessionRow
from dda_call_center import tokens
from dda_call_center.models import CallCreate, CallSession
from dda_call_center.repositories import CallRepository
from dda_call_center.tokens import (
    InvalidTokenError,
    consume_context_token,
    issue_context_token,
    sign_survey_token,
    verify_survey_token,
)
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

DB_PROJECT = Path(__file__).resolve().parents[2] / "db"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"
SYNTHETIC_SIGNING_KEY = "synthetic-survey-key-with-at-least-32-bytes"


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
        pytest.skip(f"{TEST_DATABASE_URL} is not set; skipping live-Postgres token tests")

    name = f"dda_tokens_{uuid.uuid4().hex[:12]}"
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


async def _create_call(sessions: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-{uuid.uuid4().hex}",
                language="en",
            )
        )
        return call.id


def _use_sessions(
    monkeypatch: pytest.MonkeyPatch,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    monkeypatch.setattr(tokens, "get_session_maker", lambda: sessions)


def _survey_payload(token: str) -> dict[str, object]:
    encoded = token.split(".")[1]
    padded = encoded + "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def _encode_survey_payload(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@pytest.mark.asyncio
async def test_context_token_persists_only_hashes_and_cannot_be_reused(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_sessions(monkeypatch, sessions)
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(tokens, "_now", lambda: now)
    call_id = await _create_call(sessions)

    token = await issue_context_token(call_id)

    async with sessions() as session:
        token_row = await session.scalar(select(CallContextToken))
        assert token_row is not None
        assert token_row.token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert token_row.token_hash != token
        assert token not in repr(token_row.__dict__)
        assert token_row.call_id == call_id
        assert token_row.expires_at == now + timedelta(minutes=5)
        assert token_row.consumed_at is None

    call_session = await consume_context_token(token)

    assert isinstance(call_session, CallSession)
    assert call_session.call_id == call_id
    assert call_session.expires_at == now + timedelta(minutes=15)
    assert "close_ticket" not in call_session.allowed_actions
    async with sessions() as session:
        token_row = await session.scalar(select(CallContextToken))
        session_row = await session.scalar(select(CallSessionRow))
        assert token_row is not None and token_row.consumed_at == now
        assert session_row is not None
        assert session_row.session_id_hash == hashlib.sha256(
            call_session.session_id.encode()
        ).hexdigest()
        assert session_row.session_id_hash != call_session.session_id
        assert call_session.session_id not in repr(session_row.__dict__)
        assert session_row.call_id == call_id

    with pytest.raises(InvalidTokenError) as error:
        await consume_context_token(token)
    assert token not in str(error.value)
    async with sessions() as session:
        count = await session.scalar(select(func.count()).select_from(CallSessionRow))
    assert count == 1


@pytest.mark.asyncio
async def test_context_token_expires_at_the_exact_expiry(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_sessions(monkeypatch, sessions)
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(tokens, "_now", lambda: now)
    call_id = await _create_call(sessions)
    token = await issue_context_token(call_id)

    monkeypatch.setattr(tokens, "_now", lambda: now + timedelta(minutes=5))
    with pytest.raises(InvalidTokenError):
        await consume_context_token(token)

    async with sessions() as session:
        token_row = await session.scalar(select(CallContextToken))
        count = await session.scalar(select(func.count()).select_from(CallSessionRow))
        assert token_row is not None and token_row.consumed_at is None
        assert count == 0


@pytest.mark.asyncio
async def test_context_token_concurrent_consumption_is_atomic(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_sessions(monkeypatch, sessions)
    call_id = await _create_call(sessions)
    token = await issue_context_token(call_id)

    results = await asyncio.gather(
        consume_context_token(token),
        consume_context_token(token),
        return_exceptions=True,
    )

    successes = [result for result in results if isinstance(result, CallSession)]
    failures = [result for result in results if isinstance(result, InvalidTokenError)]
    assert len(successes) == 1
    assert len(failures) == 1
    async with sessions() as session:
        count = await session.scalar(select(func.count()).select_from(CallSessionRow))
        assert count == 1


@pytest.mark.asyncio
async def test_context_token_is_bound_to_its_originating_call(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_sessions(monkeypatch, sessions)
    call_a = await _create_call(sessions)
    call_b = await _create_call(sessions)
    token_a = await issue_context_token(call_a)
    await issue_context_token(call_b)

    call_session = await consume_context_token(token_a)

    assert call_session.call_id == call_a
    assert call_session.call_id != call_b


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret_token", ["synthetic-unknown-secret-token", "synthetic-\ud800-token"]
)
async def test_unknown_context_token_error_does_not_leak_the_token(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    secret_token: str,
) -> None:
    _use_sessions(monkeypatch, sessions)

    with pytest.raises(InvalidTokenError) as error:
        await consume_context_token(secret_token)

    assert secret_token not in str(error.value)


def test_survey_token_round_trip_uses_a_synthetic_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SYNTHETIC_SIGNING_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(tokens, "_now", lambda: now)
    call_id = uuid.uuid4()

    token = sign_survey_token(call_id)

    assert verify_survey_token(token) == call_id
    payload = _survey_payload(token)
    assert payload["call_id"] == str(call_id)
    assert payload["iat"] == int(now.timestamp())
    assert payload["exp"] > payload["iat"]
    assert SYNTHETIC_SIGNING_KEY not in token


def test_survey_token_cannot_be_rebound_to_another_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SYNTHETIC_SIGNING_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    token = sign_survey_token(uuid.uuid4())
    version, _, signature = token.split(".")
    payload = _survey_payload(token)
    payload["call_id"] = str(uuid.uuid4())
    rebound = f"{version}.{_encode_survey_payload(payload)}.{signature}"

    with pytest.raises(InvalidTokenError) as error:
        verify_survey_token(rebound)

    assert rebound not in str(error.value)
    assert SYNTHETIC_SIGNING_KEY not in str(error.value)


def test_survey_token_expires_at_the_exact_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SYNTHETIC_SIGNING_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(tokens, "_now", lambda: now)
    token = sign_survey_token(uuid.uuid4())
    expiry = int(_survey_payload(token)["exp"])

    monkeypatch.setattr(
        tokens, "_now", lambda: datetime.fromtimestamp(expiry, tz=UTC)
    )
    with pytest.raises(InvalidTokenError):
        verify_survey_token(token)


def test_malformed_survey_token_encoding_has_a_value_free_error() -> None:
    malformed = f"v1.\ud800.{'A' * 43}"

    with pytest.raises(InvalidTokenError) as error:
        verify_survey_token(malformed)

    assert str(error.value) == "invalid or expired survey token"


def test_survey_token_rejects_tampering_and_missing_key_without_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SURVEY_SIGNING_KEY", SYNTHETIC_SIGNING_KEY)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "false")
    token = sign_survey_token(uuid.uuid4())
    version, payload, signature = token.split(".")
    replacement = "A" if signature[0] != "A" else "B"
    tampered = f"{version}.{payload}.{replacement}{signature[1:]}"

    with pytest.raises(InvalidTokenError) as error:
        verify_survey_token(tampered)
    assert SYNTHETIC_SIGNING_KEY not in str(error.value)
    assert tampered not in str(error.value)

    monkeypatch.delenv("SURVEY_SIGNING_KEY")
    with pytest.raises(InvalidTokenError) as error:
        sign_survey_token(uuid.uuid4())
    assert SYNTHETIC_SIGNING_KEY not in str(error.value)
