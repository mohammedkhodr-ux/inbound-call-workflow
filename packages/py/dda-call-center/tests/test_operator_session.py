"""Live-Postgres contract tests for the operator session service (plan task 3).

The service mints random 32-byte session and CSRF tokens, persists only their SHA-256 hashes,
and fails closed on unknown, expired, revoked, or wrong-role sessions. Raw tokens never appear
in a persisted record, an error message, or a repr. All identities and tokens here are
synthetic.
"""

import base64
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import db.models  # noqa: F401  (import populates the metadata tables)
import pytest
from db import metadata
from dda_call_center.operator.models import OperatorSessionRecord
from dda_call_center.operator.repository import OperatorRepository
from dda_call_center.operator.session import (
    IssuedOperatorSession,
    OperatorAuthenticationError,
    OperatorAuthorizationError,
    OperatorPrincipal,
    OperatorSessionService,
    OperatorSignInError,
)
from env.dda_call_center import Settings
from pg_support import database_url as database_url
from pg_support import sessions as sessions
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "operator_demo_enabled": True,
        "operator_session_ttl_seconds": 3600,
    }
    values.update(overrides)
    return Settings(**values)


def _record(
    *,
    session_token: str,
    csrf_token: str,
    role: str = "operator",
    expires_at: datetime,
    session_id: uuid.UUID | None = None,
) -> OperatorSessionRecord:
    return OperatorSessionRecord(
        id=session_id or uuid.uuid4(),
        operator_id="synthetic-operator",
        role=role,
        session_token_hash=_digest(session_token),
        csrf_secret_hash=_digest(csrf_token),
        expires_at=expires_at,
        created_at=datetime.now(UTC) - timedelta(minutes=5),
        revoked_at=None,
    )


def _principal(session_id: uuid.UUID, *, role: str = "operator") -> OperatorPrincipal:
    return OperatorPrincipal(
        session_id=session_id,
        operator_id="synthetic-operator",
        role=role,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def test_operator_session_settings_defaults_and_range() -> None:
    defaults = Settings()
    assert defaults.operator_demo_enabled is False
    assert defaults.operator_session_ttl_seconds == 3600
    assert Settings(operator_session_ttl_seconds=60).operator_session_ttl_seconds == 60
    assert (
        Settings(operator_session_ttl_seconds=28800).operator_session_ttl_seconds == 28800
    )
    with pytest.raises(ValidationError):
        Settings(operator_session_ttl_seconds=59)
    with pytest.raises(ValidationError):
        Settings(operator_session_ttl_seconds=28801)


@pytest.mark.asyncio
async def test_issue_mints_random_32_byte_tokens_and_persists_only_hashes(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as session:
        issued = await OperatorSessionService(session, _settings()).issue(
            "synthetic-operator"
        )

    assert isinstance(issued, IssuedOperatorSession)
    assert issued.principal.operator_id == "synthetic-operator"
    assert issued.principal.role == "operator"
    remaining = issued.principal.expires_at - datetime.now(UTC)
    assert timedelta(seconds=3500) < remaining <= timedelta(seconds=3600)

    # Both tokens carry 32 random bytes, urlsafe-base64 encoded, and differ from each other.
    for token in (issued.session_token, issued.csrf_token):
        padding = "=" * (-len(token) % 4)
        assert len(base64.urlsafe_b64decode(token + padding)) == 32
    assert issued.session_token != issued.csrf_token

    # Raw tokens are hidden from reprs and never persisted: only their SHA-256 hashes are.
    assert issued.session_token not in repr(issued)
    assert issued.csrf_token not in repr(issued)
    async with sessions() as session:
        record = await OperatorRepository(session).get_session_by_token_hash(
            _digest(issued.session_token)
        )
        assert record is not None
        assert record.id == issued.principal.session_id
        assert record.session_token_hash == _digest(issued.session_token)
        assert record.csrf_secret_hash == _digest(issued.csrf_token)
        assert record.session_token_hash != issued.session_token
        stored = repr(record) + str(record.model_dump())
        assert issued.session_token not in stored
        assert issued.csrf_token not in stored

    # A second issue mints fresh tokens rather than reusing any material.
    async with sessions() as session:
        again = await OperatorSessionService(session, _settings()).issue(
            "synthetic-operator"
        )
    assert again.session_token != issued.session_token
    assert again.csrf_token != issued.csrf_token


@pytest.mark.asyncio
async def test_revoked_and_expired_sessions_fail_closed(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    settings = _settings()
    async with sessions() as session:
        issued = await OperatorSessionService(session, settings).issue(
            "synthetic-operator"
        )

    # Sanity: the fresh session authenticates and its CSRF secret validates.
    async with sessions() as session:
        service = OperatorSessionService(session, settings)
        principal = await service.authenticate(issued.session_token)
        assert principal == issued.principal
        assert await service.validate_csrf(principal, issued.csrf_token) is True

    # Revocation fails closed for both authentication and CSRF validation.
    async with sessions() as session:
        await OperatorSessionService(session, settings).revoke(issued.session_token)
    async with sessions() as session:
        service = OperatorSessionService(session, settings)
        with pytest.raises(OperatorAuthenticationError):
            await service.authenticate(issued.session_token)
        assert (
            await service.validate_csrf(issued.principal, issued.csrf_token) is False
        )

    # An expired session fails closed the same way, even with its correct CSRF secret.
    expired_token = f"expired-{uuid.uuid4().hex}"
    expired_csrf = f"csrf-{uuid.uuid4().hex}"
    expired_id = uuid.uuid4()
    async with sessions() as session:
        await OperatorRepository(session).create_session(
            _record(
                session_token=expired_token,
                csrf_token=expired_csrf,
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
                session_id=expired_id,
            )
        )
    async with sessions() as session:
        service = OperatorSessionService(session, settings)
        with pytest.raises(OperatorAuthenticationError):
            await service.authenticate(expired_token)
        assert (
            await service.validate_csrf(_principal(expired_id), expired_csrf) is False
        )

    # An unknown token fails closed too, with a value-free error.
    unknown = f"unknown-{uuid.uuid4().hex}"
    async with sessions() as session:
        with pytest.raises(OperatorAuthenticationError) as exc_info:
            await OperatorSessionService(session, settings).authenticate(unknown)
        assert unknown not in str(exc_info.value)


@pytest.mark.asyncio
async def test_wrong_role_sessions_fail_closed(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    settings = _settings()
    token = f"viewer-{uuid.uuid4().hex}"
    csrf = f"csrf-{uuid.uuid4().hex}"
    session_id = uuid.uuid4()
    async with sessions() as session:
        await OperatorRepository(session).create_session(
            _record(
                session_token=token,
                csrf_token=csrf,
                role="viewer",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                session_id=session_id,
            )
        )

    async with sessions() as session:
        service = OperatorSessionService(session, settings)
        with pytest.raises(OperatorAuthorizationError) as exc_info:
            await service.authenticate(token)
        assert token not in str(exc_info.value)
        # Even the correct CSRF secret cannot validate a wrong-role session.
        assert (
            await service.validate_csrf(_principal(session_id, role="viewer"), csrf)
            is False
        )


@pytest.mark.asyncio
async def test_sign_in_requires_demo_enabled_and_the_synthetic_identity(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as session:
        with pytest.raises(OperatorSignInError):
            await OperatorSessionService(
                session, _settings(operator_demo_enabled=False)
            ).issue("synthetic-operator")

    async with sessions() as session:
        with pytest.raises(OperatorSignInError) as exc_info:
            await OperatorSessionService(session, _settings()).issue("someone-else")
        assert "someone-else" not in str(exc_info.value)

    # Refused sign-ins persist nothing.
    async with sessions() as session:
        table = metadata.tables["operator_sessions"]
        count = await session.scalar(select(func.count()).select_from(table))
        assert count == 0


@pytest.mark.asyncio
async def test_csrf_validation_accepts_only_the_issued_secret(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    settings = _settings()
    async with sessions() as session:
        issued = await OperatorSessionService(session, settings).issue(
            "synthetic-operator"
        )

    async with sessions() as session:
        service = OperatorSessionService(session, settings)
        principal = await service.authenticate(issued.session_token)
        assert await service.validate_csrf(principal, issued.csrf_token) is True
        # The session token is not the CSRF secret.
        assert (
            await service.validate_csrf(principal, issued.session_token) is False
        )
        # A tampered secret fails however close it is.
        tampered = issued.csrf_token[:-1] + (
            "A" if issued.csrf_token[-1] != "A" else "B"
        )
        assert await service.validate_csrf(principal, tampered) is False
        assert await service.validate_csrf(principal, "") is False
        # A principal for a session that does not exist fails closed.
        assert (
            await service.validate_csrf(_principal(uuid.uuid4()), issued.csrf_token)
            is False
        )


@pytest.mark.asyncio
async def test_revoke_of_an_unknown_token_fails_value_free(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    unknown = f"unknown-{uuid.uuid4().hex}"
    async with sessions() as session:
        with pytest.raises(OperatorAuthenticationError) as exc_info:
            await OperatorSessionService(session, _settings()).revoke(unknown)
        assert unknown not in str(exc_info.value)
