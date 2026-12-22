"""What a checkout costs on the application engine, against a live Postgres.

A short unit of work sends its own BEGIN and COMMIT and nothing else: no pre-ping, which on asyncpg
was three more round trips (BEGIN, `;`, ROLLBACK) per checkout. A connection the server closed is
replaced at checkout instead of failing the request, and DB_POOL_PRE_PING still brings the ping back.

Runs under the contract gate -- ``RUN_PG_CONTRACT=1`` plus a reachable ``DATABASE_URL``.
"""

import asyncio
import os
from collections.abc import AsyncIterator

import asyncpg
import pytest
from db import engine
from env.db import Env
from sqlalchemy import text

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

READS_PER_SCREEN = 6


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The plumbing statements sent: every transaction statement and every ping."""
    statements: list[str] = []
    execute, fetchrow = asyncpg.Connection.execute, asyncpg.Connection.fetchrow

    async def counted_execute(self: asyncpg.Connection, query: str, *args: object, **kwargs: object) -> str:
        statements.append(query.split()[0].rstrip(";").upper())
        return await execute(self, query, *args, **kwargs)

    async def counted_fetchrow(self: asyncpg.Connection, query: str, *args: object, **kwargs: object) -> object:
        if query.strip() == ";":
            statements.append("PING")
        return await fetchrow(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "execute", counted_execute)
    monkeypatch.setattr(asyncpg.Connection, "fetchrow", counted_fetchrow)
    return statements


def _fresh(monkeypatch: pytest.MonkeyPatch, **settings: object) -> None:
    for name in ("DB_POOL_PRE_PING", "DB_POOL_RECYCLE_S", "DB_POOL_SIZE", "DB_MAX_OVERFLOW"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(engine, "env", Env(database_url=os.environ["DATABASE_URL"], _env_file=None, **settings))
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_session_maker", None)


@pytest.fixture
async def defaults(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    _fresh(monkeypatch)
    yield
    await engine.dispose_engine()


async def _read() -> int:
    async with engine.get_session_maker()() as session:
        value = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        await session.commit()
        return value


@pytest.mark.usefixtures("defaults")
async def test_a_short_unit_of_work_sends_only_its_begin_and_commit(sent: list[str]) -> None:
    await _read()
    sent.clear()
    for _ in range(READS_PER_SCREEN):
        await _read()

    assert sent == ["BEGIN", "COMMIT"] * READS_PER_SCREEN


async def test_a_connection_the_server_closed_is_replaced_at_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh(monkeypatch, db_pool_size=1, db_max_overflow=0)
    try:
        async with engine.get_engine().connect() as connection:
            pooled = (await connection.get_raw_connection()).driver_connection
            killed = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        closed = asyncio.Event()
        pooled.add_termination_listener(lambda _connection: closed.set())
        admin = await asyncpg.connect(os.environ["DATABASE_URL"].replace("postgresql+asyncpg", "postgresql"))
        try:
            await admin.execute("SELECT pg_terminate_backend($1)", killed)
        finally:
            await admin.close()
        await asyncio.wait_for(closed.wait(), timeout=5)

        assert await _read() != killed
    finally:
        await engine.dispose_engine()
