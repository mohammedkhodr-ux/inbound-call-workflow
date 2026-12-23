"""A contract run drops the throwaway databases of dead test processes and keeps those of live ones.

The root ``conftest.py`` names each test process's database ``<database>_<run>_<process>``, holds a
session named after it (its lease) for the process's lifetime, and starts every run by dropping the
throwaway databases no session holds. The naming tests run everywhere; the others need the live
Postgres of ``RUN_PG_CONTRACT`` and a role allowed to create databases.
"""

import asyncio
import importlib.util
import os
import uuid
from pathlib import Path
from types import ModuleType

import pytest

_LIVE = bool(os.environ.get("RUN_PG_CONTRACT") and os.environ.get("DATABASE_URL"))
_DRIVERS = importlib.util.find_spec("sqlalchemy") is not None and importlib.util.find_spec("asyncpg") is not None
live_postgres = pytest.mark.skipif(not (_LIVE and _DRIVERS), reason="needs RUN_PG_CONTRACT and a live DATABASE_URL")


@pytest.fixture
def root_conftest(pytestconfig: pytest.Config) -> ModuleType:
    """The app's root ``conftest.py`` module, as pytest loaded it."""
    path = (pytestconfig.rootpath / "conftest.py").resolve()
    for plugin in pytestconfig.pluginmanager.get_plugins():
        if isinstance(plugin, ModuleType) and plugin.__file__ and Path(plugin.__file__).resolve() == path:
            return plugin
    pytest.fail(f"{path} is not loaded as a conftest")


@pytest.mark.parametrize(
    ("run", "process"),
    [
        ("0123456789abcdef0123456789abcdef", "gw0"),
        ("0123456789abcdef0123456789abcdef", "main"),
        ("nightly", "gw1"),  # --testrunuid nightly
        ("0123456789abcdef0123456789abcdef", "fast"),  # --tx popen//id=fast
        ("ABCDEF0123456789", "x" * 80),
    ],
)
def test_every_throwaway_name_is_one_the_prune_recognises(root_conftest, run, process) -> None:
    name = root_conftest._throwaway_name("app" * 30, run, process)

    match = root_conftest._THROWAWAY.search(name)
    assert match, name
    assert root_conftest._throwaway_name("app" * 30, match[1], match[2]) == name
    assert len(name.encode()) <= 63


def _sql(conftest: ModuleType, statement: str) -> object:
    return asyncio.run(conftest._admin(os.environ["DATABASE_URL"], statement))


def _exists(conftest: ModuleType, name: str) -> bool:
    return bool(_sql(conftest, f"SELECT count(*) FROM pg_database WHERE datname = '{name}'"))


def _drop(conftest: ModuleType, *names: str) -> None:
    for name in names:
        _sql(conftest, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _base(conftest: ModuleType) -> str:
    """The ``DATABASE_URL`` database this process's own throwaway database is named after."""
    from sqlalchemy import make_url

    own = make_url(os.environ["DATABASE_URL"]).database or ""
    match = conftest._THROWAWAY.search(own)
    assert match, f"DATABASE_URL points at {own!r}, not a throwaway database"
    return own[: match.start()]


def _isolated_base(conftest: ModuleType) -> str:
    """A base of the test's own, so the prune another test runs meanwhile never sees its databases."""
    return f"prune{uuid.uuid4().hex[:8]}_{_base(conftest)}"


async def _until_an_idle_session_ends(conftest: ModuleType, url: str, name: str) -> None:
    """Hold a plain session named ``name`` on ``url`` until the server ends it for idling."""
    from sqlalchemy.pool import NullPool

    count = f"SELECT count(*) FROM pg_stat_activity WHERE application_name = '{name}'"
    engine = conftest._engine(url, poolclass=NullPool, connect_args={"server_settings": {"application_name": name}})
    try:
        connection = await engine.connect()
        try:
            async with asyncio.timeout(30):
                while await conftest._admin(url, count):  # noqa: ASYNC110 -- the server ends the session on its own clock
                    await asyncio.sleep(0.1)
        finally:
            await connection.invalidate()
    finally:
        await engine.dispose()


@live_postgres
def test_the_prune_drops_a_dead_process_database_and_keeps_a_leased_one(root_conftest) -> None:
    from sqlalchemy import make_url

    url = os.environ["DATABASE_URL"]
    base = _isolated_base(root_conftest)
    dead = root_conftest._throwaway_name(base, uuid.uuid4().hex, "gw0")
    leased = root_conftest._throwaway_name(base, uuid.uuid4().hex, "gw0")
    release = None
    try:
        _sql(root_conftest, f'CREATE DATABASE "{dead}"')  # its process died, and its lease with it
        release = root_conftest._lease(url, leased)
        _sql(root_conftest, f'CREATE DATABASE "{leased}"')  # a live process, between two tests

        dropped, _ = asyncio.run(root_conftest._prune(url, base))
        asyncio.run(root_conftest._prune(url, _base(root_conftest)))

        assert dead in dropped
        assert not _exists(root_conftest, dead)
        assert _exists(root_conftest, leased)
        assert _exists(root_conftest, make_url(url).database)  # this process's own
    finally:
        if release is not None:
            release()
        _drop(root_conftest, dead, leased)


@live_postgres
def test_a_lease_outlives_idle_session_timeout_and_a_lost_one_releases_cleanly(root_conftest) -> None:
    from sqlalchemy import make_url

    if int(_sql(root_conftest, "SHOW server_version_num")) < 140000:
        pytest.skip("idle_session_timeout is Postgres 14+")
    url = os.environ["DATABASE_URL"]
    scratch = root_conftest._throwaway_name(_isolated_base(root_conftest), uuid.uuid4().hex, "gw0")
    sessions = f"FROM pg_stat_activity WHERE application_name = '{scratch}'"
    try:
        _sql(root_conftest, f'CREATE DATABASE "{scratch}"')
        _sql(root_conftest, f"ALTER DATABASE \"{scratch}\" SET idle_session_timeout = '1s'")
        scratch_url = make_url(url).set(database=scratch).render_as_string(False)
        release = root_conftest._lease(scratch_url, scratch)

        asyncio.run(_until_an_idle_session_ends(root_conftest, scratch_url, f"idle_{uuid.uuid4().hex}"))
        assert _sql(root_conftest, f"SELECT count(*) {sessions}"), "the server ended the idle lease"

        _sql(root_conftest, f"SELECT count(pg_terminate_backend(pid)) {sessions}")
        release()  # the server already ended the session: nothing left to close, and nothing raises
    finally:
        _drop(root_conftest, scratch)


@live_postgres
def test_the_prune_keeps_a_throwaway_named_database_another_role_owns(root_conftest) -> None:
    from sqlalchemy.exc import DBAPIError

    url = os.environ["DATABASE_URL"]
    base = _isolated_base(root_conftest)
    other_role = f"prune_other_{uuid.uuid4().hex[:8]}"
    theirs = root_conftest._throwaway_name(base, uuid.uuid4().hex, "main")
    try:
        try:
            _sql(root_conftest, f"CREATE ROLE {other_role}")
            _sql(root_conftest, f'CREATE DATABASE "{theirs}" OWNER {other_role}')
        except DBAPIError:
            pytest.skip("the role may not create another role, or a database it does not own")

        dropped, failed = asyncio.run(root_conftest._prune(url, base))

        assert theirs not in dropped
        assert not [refusal for refusal in failed if refusal.startswith(theirs)]
        assert _exists(root_conftest, theirs)
    finally:
        _drop(root_conftest, theirs)
        _sql(root_conftest, f"DROP ROLE IF EXISTS {other_role}")
