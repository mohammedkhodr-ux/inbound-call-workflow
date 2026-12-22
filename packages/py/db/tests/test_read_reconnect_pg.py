"""A dead pooled connection never fails a read, and a write is never re-run, against a live Postgres.

The checkout check is switched off here, so the pool hands out the dead connection as a silent network
drop would: the read's first statement fails on it and the read runs once more on a fresh connection.
Two ways the connection dies: the server ends it (``pg_terminate_backend``) and the client's socket drops.

Runs under the contract gate -- ``RUN_PG_CONTRACT=1`` plus a reachable ``DATABASE_URL``.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable

import asyncpg
import pytest
from db import _liveness, engine
from db.reconnect import read_only_request, read_retrying
from env.db import Env
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


@pytest.fixture
async def one_connection(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr(_liveness, "discard_closed_on_checkout", lambda _engine: None)
    monkeypatch.setattr(
        engine,
        "env",
        Env(
            database_url=os.environ["DATABASE_URL"],
            db_pool_size=1,
            db_max_overflow=0,
            db_pool_pre_ping=False,
            db_pool_recycle_s=240,
            _env_file=None,
        ),
    )
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_session_maker", None)
    yield
    await engine.dispose_engine()


async def _terminate_server_side(pid: int) -> None:
    admin = await asyncpg.connect(os.environ["DATABASE_URL"].replace("postgresql+asyncpg", "postgresql"))
    try:
        await admin.execute("SELECT pg_terminate_backend($1)", pid)
    finally:
        await admin.close()


async def _drop_client_socket(pid: int) -> None:
    async with engine.get_engine().connect() as connection:
        raw = (await connection.get_raw_connection()).driver_connection
    raw._transport.abort()
    del pid


async def _warm_then_kill(kill: Callable[[int], Awaitable[None]]) -> int:
    """Pool one connection, kill it behind the pool's back, and return the dead backend's pid."""
    async with engine.get_engine().connect() as connection:
        pid = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        raw = (await connection.get_raw_connection()).driver_connection
    closed = asyncio.Event()
    raw.add_termination_listener(lambda _connection: closed.set())
    await kill(pid)
    if not raw.is_closed():
        await asyncio.wait_for(closed.wait(), timeout=5)
    return pid


async def _pid() -> int:
    async with engine.get_session_maker()() as session:
        return (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()


KILLS = [
    pytest.param(_terminate_server_side, id="server_terminated"),
    pytest.param(_drop_client_socket, id="client_socket_dropped"),
]


@pytest.mark.usefixtures("one_connection")
@pytest.mark.parametrize("kill", KILLS)
async def test_a_read_in_a_read_only_request_succeeds_on_a_fresh_connection(
    kill: Callable[[int], Awaitable[None]],
) -> None:
    dead = await _warm_then_kill(kill)
    with read_only_request():
        assert await read_retrying(_pid) != dead


@pytest.mark.usefixtures("one_connection")
@pytest.mark.parametrize("kill", KILLS)
async def test_the_same_read_outside_a_read_only_request_fails(kill: Callable[[int], Awaitable[None]]) -> None:
    await _warm_then_kill(kill)
    with pytest.raises((DBAPIError, OSError)):
        await read_retrying(_pid)


@pytest.mark.usefixtures("one_connection")
@pytest.mark.parametrize("kill", KILLS)
async def test_a_write_first_in_a_read_only_request_is_not_retried(kill: Callable[[int], Awaitable[None]]) -> None:
    await _warm_then_kill(kill)
    attempts: list[int] = []

    async def write() -> None:
        attempts.append(1)
        async with engine.get_session_maker()() as session:
            await session.execute(text("CREATE TEMPORARY TABLE reconnect_probe (id integer)"))
            await session.commit()

    with read_only_request(), pytest.raises((DBAPIError, OSError)):
        await read_retrying(write)
    assert attempts == [1]


@pytest.mark.usefixtures("one_connection")
async def test_a_data_modifying_cte_is_not_retried() -> None:
    async with engine.get_session_maker()() as session:
        await session.execute(text("CREATE TABLE IF NOT EXISTS cte_probe (id integer)"))
        await session.execute(text("DELETE FROM cte_probe"))
        await session.commit()
    try:
        await _warm_then_kill(_terminate_server_side)
        attempts: list[int] = []

        async def write() -> None:
            attempts.append(1)
            async with engine.get_session_maker()() as session:
                insert = "WITH w AS (INSERT INTO cte_probe VALUES (1) RETURNING id) SELECT id FROM w"
                await session.execute(text(insert))
                await session.commit()

        with read_only_request(), pytest.raises((DBAPIError, OSError)):
            await read_retrying(write)
        assert attempts == [1]
    finally:
        async with engine.get_session_maker()() as session:
            await session.execute(text("DROP TABLE IF EXISTS cte_probe"))
            await session.commit()
