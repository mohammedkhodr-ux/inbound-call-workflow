"""Task 5: the shared OIDC state store — distributed, single-use callback consumption.

Runs against a disposable Postgres (`DDA_TEST_DATABASE_URL`). The store keeps only the state hash;
`consume_valid` validates state, nonce, PKCE verifier, absolute redirect URI and expiry against the
shared row, then atomically marks it consumed, so two independent store/session instances allow
exactly one success and invalid callbacks never consume the row.
"""

import asyncio
import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID

import db.models  # noqa: F401  (import populates SQLModel.metadata)
import env.db
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from db import create_engine
from db.models.dda_call_center import Call
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.security import OIDCCallback, OIDCError
from dda_call_center.services.oidc_state_store import (
    OIDCStateRecord,
    OIDCStateStore,
    digest_state,
)
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy import text

DB_PROJECT = Path(__file__).resolve().parents[2] / "db"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"
REDIRECT_URI = "https://dda.synthetic.invalid/auth/uaepass/callback"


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
            f"{TEST_DATABASE_URL} is not set; skipping live-Postgres store tests"
        )

    name = f"dda_oidc_states_{uuid.uuid4().hex[:12]}"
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


@pytest_asyncio.fixture
async def call_id(sessions: async_sessionmaker[AsyncSession]) -> UUID:
    """A backend call the state record ties to; the FK requires it to exist first."""

    async with sessions() as session:
        call = Call(
            genesys_conversation_id=f"synthetic-conversation-{uuid.uuid4().hex}",
            language="en",
        )
        session.add(call)
        await session.commit()
        return call.id


def _material(call_id: UUID, **overrides: object) -> dict[str, object]:
    state = f"synthetic-state-{uuid.uuid4().hex}"
    values: dict[str, object] = {
        "call_id": call_id,
        "state": state,
        "state_hash": hashlib.sha256(state.encode()).hexdigest(),
        "nonce": f"synthetic-nonce-{uuid.uuid4().hex}",
        "code_verifier": f"synthetic-verifier-{uuid.uuid4().hex}",
        "redirect_uri": REDIRECT_URI,
        "expires_at": datetime.now(UTC) + timedelta(minutes=5),
    }
    values.update(overrides)
    return values


def _record(values: dict[str, object]) -> OIDCStateRecord:
    return OIDCStateRecord(
        call_id=values["call_id"],
        state_hash=values["state_hash"],
        nonce=values["nonce"],
        code_verifier=values["code_verifier"],
        redirect_uri=values["redirect_uri"],
        expires_at=values["expires_at"],
    )


def _callback(values: dict[str, object], **overrides: str) -> OIDCCallback:
    params = {
        "code": "synthetic-authorization-code",
        "state": values["state"],
        "nonce": values["nonce"],
        "code_verifier": values["code_verifier"],
        "redirect_uri": values["redirect_uri"],
    }
    params.update(overrides)
    return OIDCCallback.model_validate(params)


async def _stored_row(session: AsyncSession, state_hash: object) -> OIDCStateRow | None:
    return await session.scalar(
        select(OIDCStateRow).where(OIDCStateRow.state_hash == state_hash)
    )


@pytest.mark.asyncio
async def test_create_persists_the_hash_and_never_the_raw_state(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    record = _record(values)
    async with sessions() as session:
        await OIDCStateStore(session).create(record)

    async with sessions() as session:
        row = await _stored_row(session, record.state_hash)
    assert row is not None
    assert row.call_id == record.call_id
    assert row.nonce == record.nonce
    assert row.code_verifier == record.code_verifier
    assert row.redirect_uri == REDIRECT_URI
    assert row.consumed_at is None
    columns = {column.name for column in OIDCStateRow.__table__.columns}
    assert columns == {
        "id",
        "call_id",
        "state_hash",
        "nonce",
        "code_verifier",
        "redirect_uri",
        "expires_at",
        "consumed_at",
        "created_at",
    }
    assert digest_state(cast(str, values["state"])) == record.state_hash


@pytest.mark.asyncio
async def test_consume_valid_returns_the_record_and_marks_the_row_consumed(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        consumed = await store.consume_valid(_callback(values))

    assert consumed.call_id == values["call_id"]
    assert consumed.consumed_at is not None
    assert consumed.consumed_at.tzinfo is not None
    async with sessions() as session:
        row = await _stored_row(session, values["state_hash"])
    assert row is not None and row.consumed_at is not None


@pytest.mark.asyncio
async def test_an_unknown_state_is_rejected(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        with pytest.raises(OIDCError):
            await store.consume_valid(_callback(values))


@pytest.mark.asyncio
async def test_a_replay_after_success_is_rejected(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        await store.consume_valid(_callback(values))
        with pytest.raises(OIDCError):
            await store.consume_valid(_callback(values))


@pytest.mark.asyncio
async def test_cross_instance_replay_is_rejected(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    """Two independent store/session instances share one row: the second consumption fails."""

    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session)
        second_store = OIDCStateStore(second_session)
        await first_store.create(_record(values))
        await first_store.consume_valid(_callback(values))
        with pytest.raises(OIDCError):
            await second_store.consume_valid(_callback(values))


@pytest.mark.asyncio
async def test_concurrent_valid_callbacks_allow_exactly_one_success(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session)
        second_store = OIDCStateStore(second_session)
        await first_store.create(_record(values))

        results = await asyncio.gather(
            first_store.consume_valid(_callback(values)),
            second_store.consume_valid(_callback(values)),
            return_exceptions=True,
        )

    successes = [result for result in results if isinstance(result, OIDCStateRecord)]
    failures = [result for result in results if isinstance(result, OIDCError)]
    assert len(successes) == 1
    assert len(failures) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"nonce": "synthetic-wrong-nonce"},
        {"code_verifier": "x" * 43},
        {"redirect_uri": "https://attacker.invalid/callback"},
        {"redirect_uri": "/auth/uaepass/callback"},
    ],
    ids=["nonce", "pkce-verifier", "absolute-redirect-uri", "relative-redirect-uri"],
)
async def test_invalid_callbacks_are_rejected_without_consuming_the_row(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    call_id: UUID,
    override: dict[str, str],
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        with pytest.raises(OIDCError) as excinfo:
            await store.consume_valid(_callback(values, **override))

        # Value-free failure: no callback material leaks into the error.
        message = str(excinfo.value)
        for secret in (
            values["state"],
            values["nonce"],
            values["code_verifier"],
            "synthetic-authorization-code",
        ):
            assert str(secret) not in message

        # The row is still unconsumed, so the valid callback still succeeds.
        row = await _stored_row(session, values["state_hash"])
        assert row is not None and row.consumed_at is None
        consumed = await store.consume_valid(_callback(values))
    assert consumed.call_id == values["call_id"]


@pytest.mark.asyncio
async def test_an_expired_state_is_rejected_without_consuming_the_row(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        with pytest.raises(OIDCError):
            await store.consume_valid(_callback(values))
        row = await _stored_row(session, values["state_hash"])
    assert row is not None and row.consumed_at is None


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "/auth/uaepass/callback",
        "auth/uaepass/callback",
        "ftp://dda.synthetic.invalid/cb",
        "https:///cb",
    ],
)
def test_a_relative_or_non_http_redirect_uri_is_invalid(redirect_uri: str) -> None:
    with pytest.raises(ValidationError):
        _record(_material(uuid.uuid4(), redirect_uri=redirect_uri))


def test_a_naive_expiry_is_invalid() -> None:
    with pytest.raises(ValidationError):
        _record(
            _material(uuid.uuid4(), expires_at=datetime.now() + timedelta(minutes=5))
        )
