"""Live-Postgres contract tests for operator session and append-only audit persistence."""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from db import metadata
from dda_call_center.operator.models import OperatorAuditEvent, OperatorSessionRecord
from dda_call_center.operator.repository import OperatorRepository, OperatorRepositoryError
from pg_support import database_url as database_url
from pg_support import sessions as sessions
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _session_record(**overrides: object) -> OperatorSessionRecord:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "operator_id": "synthetic-operator",
        "role": "operator",
        "session_token_hash": _digest(f"session-{uuid.uuid4().hex}"),
        "csrf_secret_hash": _digest(f"csrf-{uuid.uuid4().hex}"),
        "expires_at": now + timedelta(hours=1),
        "created_at": now,
        "revoked_at": None,
    }
    values.update(overrides)
    return OperatorSessionRecord.model_validate(values)


def _audit_event(**overrides: object) -> OperatorAuditEvent:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "operator_id": "synthetic-operator",
        "action": "contact_reveal",
        "call_id": uuid.uuid4(),
        "ticket_id": None,
        "reason": None,
        "idempotency_key": None,
        "status": "completed",
        "provider_reference": None,
        "created_at": datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
    }
    values.update(overrides)
    return OperatorAuditEvent.model_validate(values)


@pytest.mark.asyncio
async def test_session_round_trip_preserves_expiry_fields(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    record = _session_record()
    async with sessions() as session:
        created = await OperatorRepository(session).create_session(record)

    assert created == record
    assert created.expires_at.tzinfo is not None
    assert created.created_at.tzinfo is not None
    assert created.revoked_at is None

    async with sessions() as session:
        repository = OperatorRepository(session)
        fetched = await repository.get_session_by_token_hash(record.session_token_hash)
        missing = await repository.get_session_by_token_hash(_digest("missing"))

    assert fetched == record
    assert missing is None


@pytest.mark.parametrize("field", ["expires_at", "created_at", "revoked_at"])
def test_session_timestamps_must_be_timezone_aware(field: str) -> None:
    with pytest.raises(ValidationError):
        _session_record(**{field: datetime(2026, 12, 23, 12, 0)})


@pytest.mark.asyncio
async def test_session_token_hash_is_unique_and_errors_are_value_free(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    first = _session_record()
    duplicate = _session_record(session_token_hash=first.session_token_hash)
    async with sessions() as session:
        repository = OperatorRepository(session)
        await repository.create_session(first)
        with pytest.raises(OperatorRepositoryError) as exc_info:
            await repository.create_session(duplicate)

    message = str(exc_info.value)
    assert first.session_token_hash not in message
    assert duplicate.operator_id not in message
    async with sessions() as session:
        columns = metadata.tables["operator_sessions"].c
        rows = (
            await session.execute(
                select(columns.id).where(
                    columns.session_token_hash == first.session_token_hash
                )
            )
        ).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_revocation_preserves_expiry_and_missing_errors_are_value_free(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    record = _session_record()
    revoked_at = datetime(2026, 12, 23, 12, 30, tzinfo=UTC)
    async with sessions() as session:
        repository = OperatorRepository(session)
        await repository.create_session(record)
        await repository.revoke_session(record.id, revoked_at)

    async with sessions() as session:
        revoked = await OperatorRepository(session).get_session_by_token_hash(
            record.session_token_hash
        )
    assert revoked is not None
    assert revoked.revoked_at == revoked_at
    assert revoked.revoked_at.tzinfo is not None
    assert revoked.expires_at == record.expires_at
    assert revoked.created_at == record.created_at

    missing_id = uuid.uuid4()
    async with sessions() as session:
        with pytest.raises(OperatorRepositoryError) as exc_info:
            await OperatorRepository(session).revoke_session(missing_id, revoked_at)
    assert str(missing_id) not in str(exc_info.value)
    assert revoked_at.isoformat() not in str(exc_info.value)


@pytest.mark.asyncio
async def test_audit_append_and_read_are_scoped_to_call(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    call_id = uuid.uuid4()
    other_call_id = uuid.uuid4()
    reveal = _audit_event(call_id=call_id)
    note = _audit_event(
        call_id=call_id,
        action="work_note",
        ticket_id="INC0000001",
        reason="Synthetic reason",
        idempotency_key="operator:work-note:synthetic-key",
        status="pending",
        created_at=datetime(2026, 12, 23, 12, 1, tzinfo=UTC),
    )
    other = _audit_event(call_id=other_call_id)
    async with sessions() as session:
        repository = OperatorRepository(session)
        assert await repository.append_audit(reveal) == reveal
        assert await repository.append_audit(note) == note
        await repository.append_audit(other)

    async with sessions() as session:
        repository = OperatorRepository(session)
        events = await repository.list_audit_events(call_id)
        other_events = await repository.list_audit_events(other_call_id)
        empty = await repository.list_audit_events(uuid.uuid4())

    assert events == [reveal, note]
    assert other_events == [other]
    assert empty == []


@pytest.mark.asyncio
async def test_audit_idempotency_key_is_nullable_and_unique_when_present(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    key = "operator:escalation:synthetic-key"
    first = _audit_event(
        action="escalation",
        ticket_id="INC0000001",
        reason="Synthetic reason",
        idempotency_key=key,
        status="pending",
    )
    duplicate = _audit_event(
        action="escalation",
        ticket_id="INC0000001",
        reason="A different synthetic reason",
        idempotency_key=key,
        status="pending",
    )
    async with sessions() as session:
        repository = OperatorRepository(session)
        await repository.append_audit(first)
        with pytest.raises(OperatorRepositoryError) as exc_info:
            await repository.append_audit(duplicate)
        await repository.append_audit(_audit_event(idempotency_key=None))
        await repository.append_audit(_audit_event(idempotency_key=None))

    message = str(exc_info.value)
    assert key not in message
    assert duplicate.reason is not None
    assert duplicate.reason not in message
    async with sessions() as session:
        audit_ids = metadata.tables["operator_audit_events"].c.id
        rows = (await session.execute(select(audit_ids))).all()
    assert len(rows) == 3


def test_tables_contain_only_spec_fields_and_no_raw_or_revealed_values() -> None:
    assert set(metadata.tables["operator_sessions"].columns.keys()) == {
        "id",
        "operator_id",
        "role",
        "session_token_hash",
        "csrf_secret_hash",
        "expires_at",
        "created_at",
        "revoked_at",
    }
    assert set(metadata.tables["operator_audit_events"].columns.keys()) == {
        "id",
        "operator_id",
        "action",
        "call_id",
        "ticket_id",
        "reason",
        "idempotency_key",
        "status",
        "provider_reference",
        "created_at",
    }


def test_repository_exposes_no_audit_update_or_delete_methods() -> None:
    audit_methods = {
        name
        for name in dir(OperatorRepository)
        if not name.startswith("_") and "audit" in name
    }
    assert audit_methods == {"append_audit", "list_audit_events"}
