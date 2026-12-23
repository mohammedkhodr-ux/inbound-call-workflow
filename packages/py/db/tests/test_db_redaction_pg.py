"""``describe`` and ``scrub_event`` on real Postgres and asyncpg errors, whose text quotes the rejected value.

Not covered, by design: the formatted traceback and ``str(error)`` still quote it; only the Sentry event and
``describe``'s text are value-free.

Runs under the contract gate -- ``RUN_PG_CONTRACT=1`` plus a reachable ``DATABASE_URL``.
"""

import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from db import engine
from db.redaction import describe, scrub_event
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

BAD_UUID = "not-a-uuid-candidate-ada"
DUPLICATE = "ada@example.com"


@pytest.fixture
async def connection() -> AsyncIterator[AsyncConnection]:
    await engine.dispose_engine()
    async with engine.get_engine().connect() as connection:
        yield connection
    await engine.dispose_engine()


async def _failure(connection: AsyncConnection, statement: str, value: str) -> DBAPIError:
    with pytest.raises(DBAPIError) as caught:
        await connection.execute(text(statement), {"value": value})
    await connection.rollback()
    return caught.value


async def _rejected_uuid(connection: AsyncConnection) -> DBAPIError:
    """Postgres rejects the text: ``invalid input syntax for type uuid`` (22P02), quoting it."""
    return await _failure(connection, "SELECT CAST(:value AS text)::uuid", BAD_UUID)


async def _unencodable_uuid(connection: AsyncConnection) -> DBAPIError:
    """asyncpg cannot encode the parameter: its error and the codec's ``ValueError`` quote it."""
    return await _failure(connection, "SELECT CAST(:value AS uuid)", BAD_UUID)


async def _duplicate_email(connection: AsyncConnection) -> DBAPIError:
    """A second insert of the same email: ``duplicate key value`` (23505), whose detail quotes it."""
    table = f"redaction_{uuid.uuid4().hex[:8]}"
    await connection.execute(text(f"CREATE TEMPORARY TABLE {table} (email text CONSTRAINT {table}_email_key UNIQUE)"))
    await connection.execute(text(f"INSERT INTO {table} VALUES (:value)"), {"value": DUPLICATE})
    return await _failure(connection, f"INSERT INTO {table} VALUES (:value)", DUPLICATE)


def _event(error: BaseException) -> tuple[dict[str, Any], dict[str, Any]]:
    """What Sentry sends for ``error``: the chain a traceback prints, oldest first."""
    entries, current = [], error
    while current is not None:
        module = type(current).__module__
        entries.append(
            {
                "module": None if module == "builtins" else module,
                "type": type(current).__qualname__,
                "value": str(current),
            }
        )
        current = current.__cause__ if current.__suppress_context__ else current.__context__
    return {"exception": {"values": entries[::-1]}}, {"exc_info": (type(error), error, error.__traceback__)}


async def test_describe_keeps_the_sqlstate_and_names_and_drops_the_value(connection: AsyncConnection) -> None:
    rejected, duplicate = describe(await _rejected_uuid(connection)), describe(await _duplicate_email(connection))
    assert "sqlstate=22P02" in rejected and BAD_UUID not in rejected
    assert "sqlstate=23505" in duplicate and "_email_key" in duplicate and DUPLICATE not in duplicate


async def test_scrub_event_rewrites_every_entry_of_a_rejected_value(connection: AsyncConnection) -> None:
    event, hint = _event(await _rejected_uuid(connection))
    for entry in scrub_event(event, hint)["exception"]["values"]:
        assert "sqlstate=22P02" in entry["value"] and BAD_UUID not in entry["value"], entry


async def test_scrub_event_rewrites_what_the_driver_raised_from_an_unencodable_value(
    connection: AsyncConnection,
) -> None:
    event, hint = _event(await _unencodable_uuid(connection))
    entries = scrub_event(event, hint)["exception"]["values"]
    assert entries[0]["type"] == "ValueError" and entries[0]["value"] == "ValueError"
    for entry in entries:
        assert BAD_UUID not in entry["value"], entry


@pytest.mark.parametrize("fail", [_rejected_uuid, _unencodable_uuid, _duplicate_email])
async def test_scrub_event_without_a_hint_still_drops_the_value(
    connection: AsyncConnection, fail: Callable[[AsyncConnection], Awaitable[DBAPIError]]
) -> None:
    event, _ = _event(await fail(connection))
    for entry in scrub_event(event)["exception"]["values"]:
        assert BAD_UUID not in entry["value"] and DUPLICATE not in entry["value"], entry
