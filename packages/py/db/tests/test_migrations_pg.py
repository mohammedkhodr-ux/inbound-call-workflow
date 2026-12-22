"""The shipped migrations against a live Postgres: they apply, they match the models, and they revert.

The offline suite proves every model table has a revision; only a server can prove the revision
builds the table the model describes. Each run migrates a scratch database to ``heads`` and asks
Alembic's own ``check`` whether autogenerate would still emit anything, which is exactly the drift a
hand-shipped baseline can accumulate against its model.

Runs under the same gate as the other contract suites -- ``RUN_PG_CONTRACT=1`` plus a reachable
``DATABASE_URL`` (``bunx nx run db:test-pg-contract``); skipped otherwise.
"""

import asyncio
import logging
import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import db.models  # noqa: F401  (import populates SQLModel.metadata)
import env.db
import pytest
from alembic import command
from alembic.config import Config
from db import metadata
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

PROJECT = Path(__file__).resolve().parents[1]


async def _admin(statement: str) -> None:
    engine = create_async_engine(env.db.env.async_database_url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


async def _admin_on(url: str, statement: str) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


async def _scalar(url: str, statement: str) -> object:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            return await connection.scalar(text(statement))
    finally:
        await engine.dispose()


@pytest.fixture
def scratch(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Config, str]]:
    """An Alembic config pointed at a throwaway database, dropped again on the way out."""
    name = f"migrations_{uuid.uuid4().hex[:12]}"
    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    url = make_url(env.db.env.async_database_url).set(database=name).render_as_string(hide_password=False)
    config = Config(str(PROJECT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT / "src" / "db" / "migrations"))
    config.set_main_option("prepend_sys_path", str(PROJECT / "src"))
    # env.py reads the URL from settings, not alembic.ini; point that at the scratch database.
    monkeypatch.setattr(env.db.env, "database_url", url)
    try:
        yield config, url
    finally:
        monkeypatch.undo()
        asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def test_downgrade_to_base_removes_every_model_table(scratch: tuple[Config, str]) -> None:
    config, url = scratch
    command.upgrade(config, "heads")
    command.downgrade(config, "base")

    for table in metadata.tables:
        assert asyncio.run(_scalar(url, f"SELECT to_regclass('public.{table}')")) is None, table


def test_a_removed_capabilitys_branch_no_longer_blocks_the_upgrade(scratch: tuple[Config, str]) -> None:
    """``mistral apps capability remove`` deletes the capability's revision files, but a database that
    applied them still has its branch head stamped. Alembic then refused every upgrade ("Can't locate
    revision"), so a deployed app failed its pre-start migrations on the next deploy. The other
    branches migrate; the stamp and the tables stay, so the capability added back finds them applied."""
    config, url = scratch
    command.upgrade(config, "heads")
    asyncio.run(_admin_on(url, "CREATE TABLE removed_capability_probe (id integer PRIMARY KEY)"))
    asyncio.run(_admin_on(url, "INSERT INTO alembic_version (version_num) VALUES ('removed_capability_0001')"))

    command.upgrade(config, "heads")
    command.downgrade(config, "base")

    stamped = asyncio.run(_scalar(url, "SELECT string_agg(version_num, ',') FROM alembic_version"))
    assert stamped == "removed_capability_0001"
    assert asyncio.run(_scalar(url, "SELECT to_regclass('public.removed_capability_probe')")) is not None


_PROBE_REVISION = """
from alembic import op

revision = "{revision}"
down_revision = {parent!r}
branch_labels = {labels!r}
depends_on = None


def upgrade() -> None:
    op.execute("{upgrade}")


def downgrade() -> None:
    op.execute("{downgrade}")
"""


_PROBE_FILES = {
    "probe_branch_0001": (
        None,
        ("probe_branch",),
        "CREATE TABLE probe_branch (id integer PRIMARY KEY)",
        "DROP TABLE probe_branch",
    ),
    "probe_branch_0002": (
        "probe_branch_0001",
        None,
        "ALTER TABLE probe_branch ADD COLUMN note text",
        "ALTER TABLE probe_branch DROP COLUMN note",
    ),
    "probe_branch_0003": (
        "probe_branch_0001",
        None,
        "ALTER TABLE probe_branch ADD COLUMN other_path text",
        "ALTER TABLE probe_branch DROP COLUMN other_path",
    ),
    # An app's own `db:revision`, made on top of `probe_branch_0002`.
    "a1b2c3d4e5f6": (
        "probe_branch_0002",
        None,
        "CREATE TABLE app_probe (id integer PRIMARY KEY)",
        "DROP TABLE app_probe",
    ),
}


def _probe_branch(config: Config, directory: Path, *revisions: str) -> None:
    """A capability branch that is installed but behind the database: ``probe_branch_0001`` creates a
    table, ``_0002`` adds a column, and the database's own stamp will be a ``_0003`` this image lacks.
    The image's files are ``revisions`` (``_0001`` and ``_0002`` unless named), written over any
    already in ``directory``."""
    for path in directory.glob("*.py"):
        path.unlink()
    for revision in revisions or ("probe_branch_0001", "probe_branch_0002"):
        parent, labels, upgrade, downgrade = _PROBE_FILES[revision]
        (directory / f"{revision}.py").write_text(
            _PROBE_REVISION.format(
                revision=revision, parent=parent, labels=labels, upgrade=upgrade, downgrade=downgrade
            )
        )
    shipped = PROJECT / "src" / "db" / "migrations" / "versions"
    config.set_main_option("version_locations", os.pathsep.join((str(shipped), str(directory))))


def _ahead_of_the_image(url: str) -> None:
    """What a newer image left: ``probe_branch_0003`` applied (a column) and stamped."""
    asyncio.run(_admin_on(url, "ALTER TABLE probe_branch ADD COLUMN added_by_0003 text"))
    asyncio.run(
        _admin_on(
            url, "UPDATE alembic_version SET version_num = 'probe_branch_0003' WHERE version_num = 'probe_branch_0002'"
        )
    )


def _stamps(url: str) -> list[str]:
    stamped = asyncio.run(_scalar(url, "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM alembic_version"))
    return str(stamped).split(",") if stamped else []


def _probe_columns(url: str) -> object:
    return asyncio.run(
        _scalar(
            url,
            "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
            "WHERE table_name = 'probe_branch'",
        )
    )


def test_an_image_older_than_the_database_does_not_rerun_an_installed_branch(
    scratch: tuple[Config, str], tmp_path: Path
) -> None:
    """A rollback deploy runs an image whose newest revision on a branch is ``_0002`` against a database
    a newer image took to ``_0003``. The unknown ``_0003`` stamp was set aside like a removed capability's,
    so Alembic saw the branch as unapplied and re-ran ``_0001``, which failed on its existing table and
    failed the rollback's pre-start migrations. The branch counts as applied; the ``_0003`` stamp stays."""
    config, url = scratch
    _probe_branch(config, tmp_path)
    command.upgrade(config, "heads")
    _ahead_of_the_image(url)

    command.upgrade(config, "heads")

    assert "probe_branch_0003" in _stamps(url)
    assert _probe_columns(url) == "added_by_0003,id,note"


def test_a_removed_branch_and_a_rolled_back_branch_are_each_kept_in_one_run(
    scratch: tuple[Config, str], tmp_path: Path
) -> None:
    """Both kinds of unknown stamp at once: a removed capability's is set aside, the rolled-back branch
    counts as applied at its newest file, and both stamps come back with their tables untouched."""
    config, url = scratch
    _probe_branch(config, tmp_path)
    command.upgrade(config, "heads")
    _ahead_of_the_image(url)
    asyncio.run(_admin_on(url, "CREATE TABLE removed_capability_probe (id integer PRIMARY KEY)"))
    asyncio.run(_admin_on(url, "INSERT INTO alembic_version (version_num) VALUES ('removed_capability_0001')"))

    command.upgrade(config, "heads")

    assert {"probe_branch_0003", "removed_capability_0001"} <= set(_stamps(url))
    assert _probe_columns(url) == "added_by_0003,id,note"
    assert asyncio.run(_scalar(url, "SELECT to_regclass('public.removed_capability_probe')")) is not None


def test_a_downgrade_of_a_database_ahead_of_the_image_stops_before_it_runs(
    scratch: tuple[Config, str], tmp_path: Path
) -> None:
    """``db:downgrade`` on a rollback image would run ``_0002`` and ``_0001``'s downgrades under a
    ``_0003`` they know nothing of, and lose the ``_0003`` stamp with the table. It stops instead."""
    config, url = scratch
    _probe_branch(config, tmp_path)
    command.upgrade(config, "heads")
    _ahead_of_the_image(url)

    with pytest.raises(RuntimeError, match="probe_branch_0003"):
        command.downgrade(config, "base")

    assert "probe_branch_0003" in _stamps(url)
    assert _probe_columns(url) == "added_by_0003,id,note"


def test_a_rolled_back_branch_whose_newest_file_is_not_a_head_stops_the_upgrade(
    scratch: tuple[Config, str], tmp_path: Path
) -> None:
    """An app revision in the image descends from the branch's newest file, so upgrading would move the
    branch's stamp onto it and the ``_0003`` stamp could not be put back. The upgrade stops instead."""
    config, url = scratch
    _probe_branch(config, tmp_path)
    command.upgrade(config, "heads")
    _ahead_of_the_image(url)
    _probe_branch(config, tmp_path, "probe_branch_0001", "probe_branch_0002", "a1b2c3d4e5f6")

    with pytest.raises(RuntimeError, match="a1b2c3d4e5f6"):
        command.upgrade(config, "heads")

    assert "probe_branch_0003" in _stamps(url)
    assert asyncio.run(_scalar(url, "SELECT to_regclass('public.app_probe')")) is None


def test_a_stamp_older_than_a_file_on_its_branch_stops_the_upgrade(scratch: tuple[Config, str], tmp_path: Path) -> None:
    """The database is at ``_0002``, the image has ``_0003`` but no ``_0002``: they took different paths
    from ``_0001``, so neither placing the stamp nor setting it aside is safe."""
    config, url = scratch
    _probe_branch(config, tmp_path)
    command.upgrade(config, "heads")
    _probe_branch(config, tmp_path, "probe_branch_0001", "probe_branch_0003")

    with pytest.raises(RuntimeError, match="different paths"):
        command.upgrade(config, "heads")

    assert "probe_branch_0002" in _stamps(url)


def test_an_unknown_revision_of_no_branch_stops_the_upgrade_with_a_clear_message(scratch: tuple[Config, str]) -> None:
    """A stamp that names no capability branch (an app's own ``db:revision`` a newer image shipped) cannot be
    placed on a branch, so it cannot be set aside safely either: the upgrade stops and says why."""
    config, url = scratch
    command.upgrade(config, "heads")
    asyncio.run(_admin_on(url, "INSERT INTO alembic_version (version_num) VALUES ('1a2b3c4d5e6f')"))

    with pytest.raises(RuntimeError, match="1a2b3c4d5e6f"):
        command.upgrade(config, "heads")


def test_migrating_leaves_the_process_loggers_enabled(scratch: tuple[Config, str]) -> None:
    """``cli migrations`` and this suite migrate in process. Configured with ``fileConfig``'s default, env.py
    disabled every logger that existed already, so a module's warnings went silent from then on."""
    config, _ = scratch
    existing = logging.getLogger("tests.migrations.existing_logger")
    command.upgrade(config, "heads")

    assert not existing.disabled
