"""The engine module's contract, without a database.

Importing ``db.engine`` must never connect, both probes must answer ``False`` rather than raise when
Postgres is unreachable, a connection that cannot open must be counted on its pool, and disposal
must leave the module ready to build fresh engines. The unreachable server is a closed local port, so
every probe fails fast and offline; the silent one a local socket that never answers; the refusing one
a local socket that answers the startup message as Postgres does when it refuses a connection.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any

import asyncpg
import pytest
from db import engine
from env.db import Env, _to_async_url
from sqlalchemy.ext.asyncio import AsyncEngine

# Port 1 on loopback: nothing listens there, so a connection is refused immediately.
_UNREACHABLE = "postgresql://postgres@127.0.0.1:1/postgres"
_POOL_ENV_KEYS = ("DB_POOL_PRE_PING", "DB_POOL_RECYCLE_S", "DB_CONNECT_TIMEOUT_S")


@pytest.fixture
def unreachable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(engine, "env", Env(database_url=_UNREACHABLE, _env_file=None))
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_session_maker", None)
    monkeypatch.setattr(engine, "_readiness_engine", None)
    yield


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("postgresql+asyncpg://u@h/d", "postgresql+asyncpg://u@h/d", id="already_async"),
        pytest.param("postgresql://u@h/d", "postgresql+asyncpg://u@h/d", id="postgresql"),
        pytest.param("postgres://u@h/d", "postgresql+asyncpg://u@h/d", id="postgres_alias"),
        pytest.param("sqlite:///x.db", "sqlite:///x.db", id="other_driver_untouched"),
    ],
)
def test_a_database_url_is_normalised_to_the_async_driver(url: str, expected: str) -> None:
    assert _to_async_url(url) == expected
    assert Env(database_url=url, _env_file=None).async_database_url == expected


@pytest.mark.usefixtures("unreachable")
async def test_probes_answer_false_when_postgres_is_unreachable() -> None:
    assert await engine.ping(timeout_s=5.0) is False
    assert await engine.readiness_ping(timeout_s=5.0) is False
    await engine.dispose_engine()


@pytest.fixture
async def silent(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """A server that accepts connections and never answers, as Postgres behind a dropped route."""
    held: list[asyncio.StreamWriter] = []

    async def accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        held.append(writer)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"postgresql://postgres@127.0.0.1:{port}/postgres"
    monkeypatch.setattr(engine, "env", Env(database_url=url, _env_file=None))
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_session_maker", None)
    monkeypatch.setattr(engine, "_readiness_engine", None)
    yield
    await engine.dispose_engine()
    for writer in held:
        writer.close()
    server.close()
    await server.wait_closed()


@pytest.fixture
async def refusing(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A server that answers every connection's startup as Postgres refusing it with SQLSTATE `request.param`."""
    sqlstate, message = request.param

    async def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            length = int.from_bytes(await reader.readexactly(4), "big")
            body = await reader.readexactly(length - 4)
            if body[:4] != (80877103).to_bytes(4, "big"):  # the startup message, not an SSLRequest
                break
            writer.write(b"N")  # no TLS
        fields = b"".join(code + value.encode() + b"\0" for code, value in
                          ((b"S", "FATAL"), (b"V", "FATAL"), (b"C", sqlstate), (b"M", message)))  # fmt: skip
        writer.write(b"E" + (len(fields) + 5).to_bytes(4, "big") + fields + b"\0")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(refuse, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"postgresql://postgres@127.0.0.1:{port}/postgres"
    monkeypatch.setattr(engine, "env", Env(database_url=url, _env_file=None))
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_session_maker", None)
    monkeypatch.setattr(engine, "_readiness_engine", None)
    yield sqlstate
    await engine.dispose_engine()
    server.close()
    await server.wait_closed()


@pytest.fixture
def no_pool_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _POOL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("no_pool_env")
def test_a_connection_gets_five_seconds_to_open_unless_the_env_says_otherwise(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Env(_env_file=None).db_connect_timeout_s == 5.0
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "1.5")
    assert Env(_env_file=None).db_connect_timeout_s == 1.5


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_a_connect_timeout_that_is_not_a_positive_number_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", value)
    with pytest.raises(ValueError):
        Env(_env_file=None)


@pytest.mark.usefixtures("silent")
async def test_the_app_pool_gives_up_on_a_server_that_never_answers_after_the_connect_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    impatient = Env(database_url=engine.env.database_url, db_connect_timeout_s=0.3, _env_file=None)
    monkeypatch.setattr(engine, "env", impatient)
    endings: list[type[BaseException]] = []
    connect = asyncpg.connect

    async def watched(*args: Any, **kwargs: Any) -> asyncpg.Connection:
        try:
            return await connect(*args, **kwargs)
        except BaseException as error:
            endings.append(type(error))
            raise

    monkeypatch.setattr(asyncpg, "connect", watched)
    assert await engine.ping(timeout_s=20.0) is False

    assert endings == [TimeoutError]


@pytest.mark.usefixtures("no_pool_env", "unreachable")
async def test_the_engine_pool_takes_its_recycle_age_and_ping_setting_from_the_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[tuple[bool, int]] = []
    real = engine.create_async_engine

    def spy(url: str, **options: Any) -> AsyncEngine:
        made.append((options["pool_pre_ping"], options["pool_recycle"]))
        return real(url, **options)

    monkeypatch.setattr(engine, "create_async_engine", spy)
    engine.get_engine()
    await engine.dispose_engine()

    pinging = Env(database_url=_UNREACHABLE, db_pool_pre_ping=True, db_pool_recycle_s=60, _env_file=None)
    monkeypatch.setattr(engine, "env", pinging)
    engine.get_engine()
    await engine.dispose_engine()
    assert made == [(False, 240), (True, 60)]


@pytest.mark.usefixtures("unreachable")
async def test_every_engine_hides_bound_parameters_from_its_errors() -> None:
    assert engine.get_engine().sync_engine.hide_parameters is True
    assert engine._get_readiness_engine().sync_engine.hide_parameters is True
    await engine.dispose_engine()
