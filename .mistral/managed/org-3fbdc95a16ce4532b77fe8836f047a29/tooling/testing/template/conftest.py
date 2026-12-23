"""Workspace-wide pytest bootstrap, loaded before any test module is imported.

The repo-root ``.env`` is loaded first, without overriding the shell, as core's ``env`` package does
when collection imports it, so every decision below sees the environment the tests will see.

`mistralai.workflows` builds a `WorkerConfig` at import time, whose `agent` field reads an unprefixed
`AGENT` variable. A machine that exports `AGENT` makes every SDK import fail. `AGENT` means nothing
to this repo, so it is dropped here. One kept in ``.env`` is dropped too, but the ``env`` package
loads ``.env`` again when imported and brings it back: remove it from ``.env``.

Payload encryption, the Mistral SDK's telemetry and the workspace secrets source are forced off for
deterministic tests, because a ``.env`` that sets ``TEMPORAL_PAYLOAD_ENCRYPTION__MODE``,
``MISTRAL_SDK_TELEMETRY`` or ``MISTRAL_API_KEY`` would turn an offline suite into a live call: with
telemetry on, every recorded model call exports its spans to the Mistral API and waits on it, and
with a key every settings class would read the workspace's secrets instead of the test's own values.

The live-Postgres contract suites (``*_pg.py``, run when ``RUN_PG_CONTRACT`` is set) create and drop
their tables in the database they are given. So they never get the ``DATABASE_URL`` database itself:
every process that runs tests (each pytest-xdist worker, or the single process of a run without
``-n`` such as ``db:test-pg-contract``) gets a database of its own, created empty when it starts and
dropped when it ends. A running stack's tables are never touched, and two workers never race on the
same tables or types. ``DATABASE_URL`` and ``RUN_PG_CONTRACT`` may be exported or only in ``.env``;
the role must be allowed to create databases.

An activity called outside a worker retries inline through ``tenacity`` with real exponential
backoff, so a test of a failing model call sleeps 6-14 s per run. The retries still happen, in the
same number; only the wait between them is dropped, and only on that SDK path: every other
``tenacity`` policy keeps its waits.

``metric_reader`` gives a test what the code under test recorded through the global meter
provider. OpenTelemetry takes one global provider per process, so the first test that asks for it
installs an in-memory one for the whole run.
"""

import asyncio
import hashlib
import importlib.util
import os
import re
import uuid
import warnings
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

if importlib.util.find_spec("dotenv") is not None:  # without it, the env package cannot read .env either
    from dotenv import load_dotenv

    load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env", override=False)

_stray_agent = os.environ.pop("AGENT", None)
if _stray_agent is not None:
    warnings.warn(
        "Dropped a stray AGENT from the environment: it is read by the Mistral "
        "SDK's WorkerConfig and would abort collection. Unset it in your shell or .env to silence this.",
        RuntimeWarning,
        stacklevel=1,
    )

os.environ["TEMPORAL_PAYLOAD_ENCRYPTION"] = "null"
os.environ["MISTRAL_SDK_TELEMETRY"] = "false"
os.environ["MISTRAL_SECRETS_ENABLED"] = "false"


@pytest.fixture(autouse=True)
def _no_activity_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        import tenacity
        from mistralai.workflows.core import activity
    except ImportError:
        return
    if not hasattr(activity, "tenacity"):
        return

    class _NoBackoff:
        """``tenacity`` as the SDK's activity module sees it, with no wait between retries."""

        @staticmethod
        def wait_exponential(*_args: object, **_kwargs: object) -> tenacity.wait.wait_base:
            return tenacity.wait_none()

        def __getattr__(self, name: str) -> object:
            return getattr(tenacity, name)

    monkeypatch.setattr(activity, "tenacity", _NoBackoff())


@pytest.fixture(autouse=True)
def _workflows_run_inline_outside_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run a workflow awaited outside a worker in process, as ``mistralai-workflows`` 3 did.

    The workflows capability's ``run_workflows_inline``, applied to every test of an app that has it.
    """
    try:
        from mistralai_capabilities.workflows.testing import run_workflows_inline
    except ImportError:
        return
    run_workflows_inline(monkeypatch)


class MetricPoints:
    """The data points recorded since the test started."""

    def __init__(self, reader: "InMemoryMetricReader") -> None:
        self._reader = reader
        # (metric name, point). A delta point holds only what was recorded since the previous
        # collection, so each one is kept. Any other point (an observable instrument's level, a
        # cumulative sum) restates its series at every collection, so only the latest collection's
        # are kept: a series its callback stopped reporting is gone, as it is from the SDK's export.
        self._delta: list[tuple[str, Any]] = []
        self._latest: list[tuple[str, Any]] = []

    def _collect(self) -> None:
        from opentelemetry.sdk.metrics.export import AggregationTemporality

        data = self._reader.get_metrics_data()
        latest: list[tuple[str, Any]] = []
        resource_metrics = data.resource_metrics if data is not None else []
        for metric in (m for r in resource_metrics for s in r.scope_metrics for m in s.metrics):
            delta = getattr(metric.data, "aggregation_temporality", None) == AggregationTemporality.DELTA
            (self._delta if delta else latest).extend((metric.name, point) for point in metric.data.data_points)
        self._latest = latest

    def points(self, name: str, attributes: Mapping[str, object] | None = None, **matching: object) -> list[Any]:
        """The points of metric `name` whose attributes include `attributes` and `matching`.

        Each recorded point once, whatever the instrument: an observable instrument's latest level.
        Pass dotted keys in the mapping: `points("http.server.request.duration", {"http.route": "/x"})`.
        """
        wanted = {**(attributes or {}), **matching}
        self._collect()
        return [
            point
            for metric_name, point in [*self._delta, *self._latest]
            if metric_name == name
            if all(point.attributes.get(key) == value for key, value in wanted.items())
        ]

    def total(self, name: str, attributes: Mapping[str, object] | None = None) -> float:
        """What metric `name` recorded on the points matching `attributes`, 0 if none.

        The sum of a counter's or up-down counter's values, an observable instrument's current level,
        or the number of a histogram's recordings (each point's `count`), so a test asserts one number
        rather than summing points.
        """
        return sum(point.count if hasattr(point, "count") else point.value for point in self.points(name, attributes))


_metric_reader: "InMemoryMetricReader | None" = None


@pytest.fixture
def metric_reader() -> Iterator[MetricPoints]:
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider, UpDownCounter
    from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader

    global _metric_reader
    if _metric_reader is None:
        # Delta: each collection holds only what was recorded since the previous one, for every
        # synchronous instrument (FastAPI's http.server.active_requests is an UpDownCounter).
        delta = AggregationTemporality.DELTA
        reader = InMemoryMetricReader(preferred_temporality={Counter: delta, UpDownCounter: delta, Histogram: delta})
        provider = MeterProvider(metric_readers=[reader])
        metrics.set_meter_provider(provider)
        if metrics.get_meter_provider() is not provider:
            pytest.fail("A meter provider was installed before metric_reader; unset OTEL_METRICS_ENDPOINT")
        _metric_reader = reader
    _metric_reader.get_metrics_data()  # drop what earlier tests recorded
    yield MetricPoints(_metric_reader)


def _engine(url: str, **options: Any) -> "AsyncEngine":
    """An asyncpg engine on ``url`` whose statements run outside a transaction."""
    from sqlalchemy import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    return create_async_engine(
        make_url(url).set(drivername="postgresql+asyncpg"), isolation_level="AUTOCOMMIT", **options
    )


async def _admin(url: str, statement: str) -> object:
    """Run ``statement`` outside a transaction (``CREATE DATABASE`` refuses one), over asyncpg."""
    from sqlalchemy import text

    engine = _engine(url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text(statement))
            return result.scalar() if result.returns_rows else None
    finally:
        await engine.dispose()


def _throwaway_name(database: str, run: str, process: str) -> str:
    """``<database>_<run>_<process>``: the database a test process runs the contract suites in.

    The name always matches ``_THROWAWAY``, so ``_prune`` can find it: a run id that does not start
    with 12 hex digits (``--testrunuid nightly``) becomes 12 hex digits of its hash, and a process id
    other than ``gwN`` or ``main`` (``--tx popen//id=fast``) becomes ``gw`` and digits of its hash.
    Ids already in that form are kept, so the name of a name's own parts is the name itself.
    """
    if not re.fullmatch(r"[0-9a-f]{12}", run[:12]):
        run = hashlib.sha256(run.encode()).hexdigest()
    if not re.fullmatch(r"gw[0-9]+|main", process):
        process = f"gw{int(hashlib.sha256(process.encode()).hexdigest()[:12], 16)}"
    suffix = f"_{run[:12]}_{process}"
    # Postgres truncates identifiers to 63 bytes; keep the suffix whole so the name stays unique.
    return database.encode()[: 63 - len(suffix)].decode(errors="ignore") + suffix


_THROWAWAY = re.compile(r"_([0-9a-f]{12})_(gw[0-9]+|main)$")


async def _prune(url: str, database: str) -> tuple[list[str], list[str]]:
    """Drop the throwaway databases of ``database`` that no live test process holds.

    A process leases its database before creating it (``_lease``) and keeps the lease until after the
    drop, so a database whose name is in no session of ``pg_stat_activity``, as either its database
    or its application name, belongs to a process that is gone. Only databases the connecting role
    owns are candidates, as every throwaway database of this ``DATABASE_URL`` is. The candidates and
    the sessions are read in one statement, the databases first, so a database created after the read
    is not listed. The DROP has no ``FORCE``: Postgres refuses it while any session is connected, and
    that database is skipped. Returns the names dropped and, for any other refusal, ``name: error``;
    a lost connection ends the prune there.
    """
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    engine = _engine(url)
    dropped: list[str] = []
    failed: list[str] = []
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT d.datname FROM pg_database d WHERE NOT EXISTS (SELECT 1 FROM pg_stat_activity a"
                    " WHERE a.datname = d.datname OR a.application_name = d.datname)"
                    " AND d.datdba = (SELECT oid FROM pg_roles WHERE rolname = current_user)"
                )
            )
            for (name,) in rows.all():
                match = _THROWAWAY.search(name)
                if not match or name != _throwaway_name(database, match[1], match[2]):
                    continue
                try:
                    # Not injectable: `name` is one of this role's own databases, read above, matched
                    # to a throwaway name this file builds, and quoted as an identifier.
                    drop = 'DROP DATABASE IF EXISTS "' + name.replace('"', '""') + '"'
                    # wiz-scan-ignore
                    await connection.execute(text(drop))  # nosemgrep: avoid-sqlalchemy-text
                except DBAPIError as exc:
                    if getattr(exc.orig, "sqlstate", None) == "55006":
                        continue  # object_in_use: a process connected to it since the read
                    failed.append(f"{name}: {exc.orig}")
                    if exc.connection_invalidated:
                        break
                    continue
                dropped.append(name)
    finally:
        await engine.dispose()
    return dropped, failed


def _lease(url: str, name: str) -> Callable[[], None]:
    """Hold a session named ``name`` on the server until the returned function closes it.

    ``_prune`` keeps every database a session is named after. The process opens this before it
    creates its database and closes it after the drop; if the process dies, the server ends the
    session with it, and the next run's prune drops the database. The session sits idle for the whole
    run, so it turns off Postgres's ``idle_session_timeout`` (14 and later) for itself; a proxy that
    drops idle connections in between still ends the lease early.
    """
    from sqlalchemy.pool import NullPool

    async def hold(engine: "AsyncEngine") -> "AsyncConnection":
        connection = await engine.connect()
        try:
            if connection.dialect.server_version_info >= (14,):
                await connection.exec_driver_sql("SET idle_session_timeout = 0")
        except BaseException:
            await connection.close()
            raise
        return connection

    loop = asyncio.new_event_loop()
    # AUTOCOMMIT: the lease is never idle in a transaction.
    engine = _engine(url, poolclass=NullPool, connect_args={"server_settings": {"application_name": name}})

    def shut() -> None:
        try:
            loop.run_until_complete(engine.dispose())
        finally:
            loop.close()

    try:
        connection = loop.run_until_complete(hold(engine))
    except BaseException:
        shut()
        raise

    def release() -> None:
        try:
            loop.run_until_complete(connection.close())
        except Exception:  # the server already ended the session: nothing to close
            pass
        finally:
            shut()

    return release


def pytest_configure(config: pytest.Config) -> None:
    """Point the ``DATABASE_URL`` of each test process at a database of its own (``<database>_<run>_<process>``).

    Runs before collection, so every test module reads the new URL. Each xdist worker names its
    database after the xdist run and its id (``gw0``...); a run without ``-n`` is one process, named
    ``main`` with a run id of its own. The run's id is in the name, so two runs against one server
    never share a database, and the process drops only the one it created. A process killed before its
    cleanup (OOM, segfault, ``os._exit``) leaves its database behind until the next run: the process
    that starts a run drops every throwaway database of this ``DATABASE_URL`` that no live process
    holds (``_prune``), so a run going on against the same server keeps its own.

    The process that starts the run first checks that the role may create databases, so a refusal
    stops the run once instead of crashing every worker. Without the contract suites, for
    ``--collect-only``, ``--help`` or ``--markers``, or in an app without the Postgres drivers, the URL
    is left alone.
    """
    url = os.environ.get("DATABASE_URL")
    if not (url and os.environ.get("RUN_PG_CONTRACT")):
        return
    if importlib.util.find_spec("sqlalchemy") is None or importlib.util.find_spec("asyncpg") is None:
        return
    from sqlalchemy import exc as sa_exc
    from sqlalchemy import make_url

    shared = make_url(url)
    base = shared.database or shared.username or "postgres"
    # ``workerinput`` exists only on a real xdist worker, never in a pytest a test starts from one.
    workerinput = getattr(config, "workerinput", None)
    if workerinput is None:
        if config.option.collectonly or config.option.help or config.option.markers:
            return
        try:
            allowed = asyncio.run(
                _admin(url, "SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")
            )
        except (OSError, sa_exc.SQLAlchemyError) as exc:
            where = shared.host or "the local socket"
            raise pytest.UsageError(
                f"RUN_PG_CONTRACT: could not connect to {where} as {shared.username!r}: {exc}"
            ) from exc
        if not allowed:
            raise pytest.UsageError(
                f"RUN_PG_CONTRACT runs the contract suites in a throwaway database, never in "
                f"{shared.database or shared.username!r} itself, and the role {shared.username!r} may not create one. "
                "Grant it CREATEDB."
            )
        dropped, failed = asyncio.run(_prune(url, base))
        for name in dropped:
            print(f"RUN_PG_CONTRACT: dropped {name}, left behind by a test process that died")  # noqa: T201
        for refusal in failed:
            print(f"RUN_PG_CONTRACT: could not drop {refusal}")  # noqa: T201
        # xdist spawns workers only with a distribution mode AND nodes (``-n``/``--tx``); a bare
        # ``--dist`` runs every test here, so it gets a database like any single process.
        if getattr(config.option, "dist", "no") != "no" and getattr(config.option, "tx", None):
            return  # the xdist controller runs no test; each worker creates its own database
    if workerinput:
        run, process = workerinput["testrunuid"], workerinput["workerid"]
    else:
        run, process = uuid.uuid4().hex, "main"
    name = _throwaway_name(base, run, process)
    quoted = '"' + name.replace('"', '""') + '"'
    # Cleanups run last-in first-out: the DROP, then the lease's release.
    config.add_cleanup(_lease(url, name))
    asyncio.run(_admin(url, f"CREATE DATABASE {quoted}"))
    os.environ["DATABASE_URL"] = shared.set(database=name).render_as_string(hide_password=False)
    config.add_cleanup(lambda: asyncio.run(_admin(url, f"DROP DATABASE IF EXISTS {quoted} WITH (FORCE)")))


#: ``-n auto`` counts the CPUs of the machine, and a CI pod sees every core of its node: dozens of
#: workers on a 4-CPU, 16 GiB pod, which starves it until the run hangs.
MAX_XDIST_WORKERS = 8


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    del config
    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None
    return max(1, min(os.cpu_count() or 1, MAX_XDIST_WORKERS))
