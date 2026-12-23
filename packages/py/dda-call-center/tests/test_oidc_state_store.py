"""Task 5 (hardened): the shared OIDC state store — atomic claim/finalize/release.

Runs against a disposable Postgres (`DDA_TEST_DATABASE_URL`). Only the state hash and the claim
token hash are persisted. `claim_valid` atomically claims an unconsumed, unexpired, unclaimed row
with a short claim expiry; `finalize` conditionally consumes that claim and inserts the identity in
one transaction; `release` clears the claim so provider/validation failures stay retryable and
claim expiry recovers interrupted workers. Two independent store/session instances allow exactly
one winner, and cross-instance replay fails. All failures are value-free.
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
from db.models.dda_call_center import Call, CallIdentity
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.models import OIDCStateClaim, OIDCStateRecord, VerifiedIdentity
from dda_call_center.security import OIDCCallback, OIDCError
from dda_call_center.services import oidc_state_store
from dda_call_center.services.oidc_state_store import (
    IdentityAlreadyVerifiedError,
    OIDCStateExistsError,
    OIDCStateStore,
    OIDCStateStoreError,
    digest_state,
)
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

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
        call_id=cast(UUID, values["call_id"]),
        state_hash=cast(str, values["state_hash"]),
        nonce=cast(str, values["nonce"]),
        code_verifier=cast(str, values["code_verifier"]),
        redirect_uri=cast(str, values["redirect_uri"]),
        expires_at=cast(datetime, values["expires_at"]),
    )


def _callback(values: dict[str, object]) -> OIDCCallback:
    return OIDCCallback(
        code="synthetic-authorization-code", state=cast(str, values["state"])
    )


def _identity(subject: str = "synthetic-uaepass-subject") -> VerifiedIdentity:
    return VerifiedIdentity(subject=subject, full_name="Synthetic Caller")


async def _stored_row(session: AsyncSession, state_hash: object) -> OIDCStateRow | None:
    return await session.scalar(
        select(OIDCStateRow).where(OIDCStateRow.state_hash == state_hash)
    )


@pytest.mark.asyncio
async def test_create_persists_only_hashes_and_no_claim(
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
    assert row.claim_token_hash is None
    assert row.claim_expires_at is None
    columns = {column.name for column in OIDCStateRow.__table__.columns}
    assert columns == {
        "id",
        "call_id",
        "state_hash",
        "nonce",
        "code_verifier",
        "redirect_uri",
        "expires_at",
        "claim_token_hash",
        "claim_expires_at",
        "consumed_at",
        "created_at",
    }
    assert digest_state(cast(str, values["state"])) == record.state_hash


@pytest.mark.asyncio
async def test_one_active_state_per_call(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    first = _material(call_id)
    second = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(first))
        with pytest.raises(OIDCStateExistsError):
            await store.create(_record(second))

    async with sessions() as session:
        rows = (
            await session.execute(
                select(OIDCStateRow).where(OIDCStateRow.call_id == call_id)
            )
        ).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_retires_an_expired_state_so_a_new_flow_can_start(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    call_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_now = oidc_state_store._now
    expired = _material(call_id, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    async with sessions() as session:
        await OIDCStateStore(session).create(_record(expired))

    # Time moves past the first state's expiry: a new flow may start for the same call.
    monkeypatch.setattr(
        oidc_state_store, "_now", lambda: real_now() + timedelta(minutes=10)
    )
    fresh = _material(call_id)
    async with sessions() as session:
        await OIDCStateStore(session).create(_record(fresh))
        retired = await _stored_row(session, expired["state_hash"])
        active = await _stored_row(session, fresh["state_hash"])
    assert retired is not None and retired.consumed_at is not None
    assert active is not None and active.consumed_at is None


@pytest.mark.asyncio
async def test_claim_valid_returns_the_stored_material_and_marks_the_row_claimed(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        claim = await store.claim_valid(_callback(values))

    assert isinstance(claim, OIDCStateClaim)
    assert claim.call_id == call_id
    assert claim.nonce == values["nonce"]
    assert claim.code_verifier == values["code_verifier"]
    assert claim.redirect_uri == REDIRECT_URI
    assert claim.claim_token
    async with sessions() as session:
        row = await _stored_row(session, values["state_hash"])
    assert row is not None
    assert row.claim_token_hash == digest_state(claim.claim_token)
    assert row.claim_token_hash != claim.claim_token  # only the hash is persisted
    assert row.claim_expires_at is not None
    assert row.consumed_at is None


@pytest.mark.asyncio
async def test_claim_rejects_an_unknown_state(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        with pytest.raises(OIDCError) as excinfo:
            await OIDCStateStore(session).claim_valid(_callback(values))
    assert cast(str, values["state"]) not in str(excinfo.value)


@pytest.mark.asyncio
async def test_claim_rejects_an_expired_state_without_claiming_it(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        with pytest.raises(OIDCError):
            await store.claim_valid(_callback(values))
        row = await _stored_row(session, values["state_hash"])
    assert row is not None
    assert row.claim_token_hash is None
    assert row.consumed_at is None


@pytest.mark.asyncio
async def test_concurrent_claims_allow_exactly_one_winner(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session)
        second_store = OIDCStateStore(second_session)
        await first_store.create(_record(values))

        results = await asyncio.gather(
            first_store.claim_valid(_callback(values)),
            second_store.claim_valid(_callback(values)),
            return_exceptions=True,
        )

    wins = [result for result in results if isinstance(result, OIDCStateClaim)]
    losses = [result for result in results if isinstance(result, OIDCError)]
    assert len(wins) == 1
    assert len(losses) == 1


@pytest.mark.asyncio
async def test_cross_instance_second_claim_fails_while_claimed(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session)
        second_store = OIDCStateStore(second_session)
        await first_store.create(_record(values))
        await first_store.claim_valid(_callback(values))
        with pytest.raises(OIDCError):
            await second_store.claim_valid(_callback(values))


@pytest.mark.asyncio
async def test_claim_expiry_recovers_an_interrupted_worker(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    call_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_now = oidc_state_store._now
    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session, claim_ttl=timedelta(seconds=30))
        second_store = OIDCStateStore(second_session, claim_ttl=timedelta(seconds=30))
        await first_store.create(_record(values))
        stale_claim = await first_store.claim_valid(_callback(values))

        # The first worker dies; time moves past the claim expiry but before the state expiry.
        monkeypatch.setattr(
            oidc_state_store, "_now", lambda: real_now() + timedelta(seconds=31)
        )
        recovered = await second_store.claim_valid(_callback(values))
        assert recovered.claim_token != stale_claim.claim_token

        # The interrupted worker's late finalize must fail: its claim token was superseded.
        with pytest.raises(OIDCError):
            await first_store.finalize(stale_claim, _identity())
        # The recovering worker finalizes successfully.
        identity = await second_store.finalize(recovered, _identity())
    assert identity.authenticated_at is not None


@pytest.mark.asyncio
async def test_finalize_consumes_the_claim_and_inserts_identity_in_one_transaction(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        claim = await store.claim_valid(_callback(values))
        identity = await store.finalize(claim, _identity())

    assert identity.subject == "synthetic-uaepass-subject"
    assert identity.authenticated_at is not None
    assert identity.authenticated_at.tzinfo is not None
    async with sessions() as session:
        row = await _stored_row(session, values["state_hash"])
        assert row is not None
        assert row.consumed_at is not None
        assert row.claim_token_hash is None
        assert row.claim_expires_at is None
        stored_identity = await session.scalar(
            select(CallIdentity).where(CallIdentity.call_id == call_id)
        )
    assert stored_identity is not None
    assert stored_identity.subject == "synthetic-uaepass-subject"


@pytest.mark.asyncio
async def test_finalize_is_atomic_when_the_identity_insert_fails(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    """A failing identity insert rolls back the consumption: the claim row stays unconsumed."""

    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        claim = await store.claim_valid(_callback(values))
        with pytest.raises(OIDCStateStoreError):
            # subject exceeds the column length, so the insert fails at the database.
            await store.finalize(claim, _identity("x" * 300))
        row = await _stored_row(session, values["state_hash"])
        assert row is not None
        assert row.consumed_at is None
        identities = (
            await session.execute(
                select(CallIdentity).where(CallIdentity.call_id == call_id)
            )
        ).all()
    assert identities == []


@pytest.mark.asyncio
async def test_finalize_replay_fails_and_cross_instance_replay_fails(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session)
        second_store = OIDCStateStore(second_session)
        await first_store.create(_record(values))
        claim = await first_store.claim_valid(_callback(values))
        await first_store.finalize(claim, _identity())

        with pytest.raises(OIDCError):
            await first_store.finalize(claim, _identity())
        # A second worker cannot claim or finalize the consumed state either.
        with pytest.raises(OIDCError):
            await second_store.claim_valid(_callback(values))


@pytest.mark.asyncio
async def test_finalize_with_a_released_claim_fails_without_consuming(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        claim = await store.claim_valid(_callback(values))
        await store.release(claim)
        with pytest.raises(OIDCError):
            await store.finalize(claim, _identity())
        row = await _stored_row(session, values["state_hash"])
    assert row is not None and row.consumed_at is None


@pytest.mark.asyncio
async def test_release_makes_provider_failure_retryable(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        claim = await store.claim_valid(_callback(values))
        await store.release(claim)

        row = await _stored_row(session, values["state_hash"])
        assert row is not None
        assert row.claim_token_hash is None
        assert row.claim_expires_at is None
        assert row.consumed_at is None

        # The same callback can be claimed again after the release.
        retried = await store.claim_valid(_callback(values))
        assert retried.claim_token != claim.claim_token


@pytest.mark.asyncio
async def test_release_is_idempotent_and_a_stale_release_clears_nothing(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as first_session, sessions() as second_session:
        first_store = OIDCStateStore(first_session)
        second_store = OIDCStateStore(second_session)
        await first_store.create(_record(values))
        stale_claim = await first_store.claim_valid(_callback(values))
        await first_store.release(stale_claim)
        await first_store.release(stale_claim)  # idempotent

        new_claim = await second_store.claim_valid(_callback(values))
        # The interrupted worker's late release must not clear the new claim.
        await first_store.release(stale_claim)
        row = await _stored_row(first_session, values["state_hash"])
        assert row is not None
        assert row.claim_token_hash == digest_state(new_claim.claim_token)


@pytest.mark.asyncio
async def test_finalize_never_replaces_a_verified_identity(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    first = _material(call_id)
    second = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(first))
        claim = await store.claim_valid(_callback(first))
        await store.finalize(claim, _identity("original-subject"))

        # A second state for the same call (created before the identity landed) must not replace it.
        await store.create(_record(second))
        second_claim = await store.claim_valid(_callback(second))
        with pytest.raises(IdentityAlreadyVerifiedError):
            await store.finalize(second_claim, _identity("attacker-subject"))

        row = await _stored_row(session, second["state_hash"])
        assert row is not None and row.consumed_at is None
        identities = (
            await session.execute(
                select(CallIdentity).where(CallIdentity.call_id == call_id)
            )
        ).all()
    assert len(identities) == 1
    assert identities[0][0].subject == "original-subject"


@pytest.mark.asyncio
async def test_store_errors_are_value_free(
    database_url: str, sessions: async_sessionmaker[AsyncSession], call_id: UUID
) -> None:
    values = _material(call_id)
    async with sessions() as session:
        store = OIDCStateStore(session)
        await store.create(_record(values))
        claim = await store.claim_valid(_callback(values))
        with pytest.raises(OIDCError) as excinfo:
            await store.finalize(
                OIDCStateClaim(
                    claim_token="synthetic-forged-claim-token",
                    call_id=call_id,
                    nonce=cast(str, values["nonce"]),
                    code_verifier=cast(str, values["code_verifier"]),
                    redirect_uri=REDIRECT_URI,
                ),
                _identity(),
            )
        message = str(excinfo.value)
        for secret in (
            values["state"],
            values["nonce"],
            values["code_verifier"],
            claim.claim_token,
            "synthetic-forged-claim-token",
        ):
            assert str(secret) not in message
        # The forged finalize consumed nothing.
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
