"""Alembic environment configured for async SQLAlchemy (asyncpg) + SQLModel.

The connection URL is taken from db settings (``DATABASE_URL``, normalized
to the asyncpg driver) rather than alembic.ini, and ``target_metadata`` is
``SQLModel.metadata`` populated by importing every model module. Autogenerate only diffs the
tables those models declare (``db.schema_filter``), so tables a library or extension owns are left
alone.

The migration set is one independent branch per capability that owns a table (each rooted at
``down_revision = None`` and labelled with the capability id), so it may have several heads:
upgrade to ``heads``, never ``head``. Removing such a capability deletes its branch, and an image older
than the database stops short on one, so a database can keep a stamp no file resolves;
``unknown_revisions_set_aside`` migrates around it without re-running anything.
"""

import asyncio
import logging
from collections.abc import Generator
from contextlib import contextmanager
from logging.config import fileConfig

import db.models  # noqa: F401  (import populates SQLModel.metadata)
from alembic import context
from alembic.runtime.migration import MigrationContext, RevisionStep
from db import create_engine
from db import metadata as target_metadata
from db.revision_id import parse_capability_revision
from db.schema_filter import include_object
from env.db import env
from sqlalchemy import inspect, pool, text
from sqlalchemy.engine import Connection

# Several processes can upgrade at once, such as API instances that each migrate as they start. This
# Postgres advisory lock makes them take turns, so the later ones find the database already upgraded.
MIGRATION_LOCK_KEY = int.from_bytes(b"migrate")

config = context.config

# Not `fileConfig`'s default, which disables every logger that exists already: `cli migrations` and
# the migration tests run this in a process whose own loggers would then go silent.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


logger = logging.getLogger("alembic.env")


@contextmanager
def unknown_revisions_set_aside(connection: Connection, migration_context: MigrationContext) -> Generator[None]:
    """Hide from Alembic the applied revisions no file here defines, and stamp them back after.

    Alembic refuses every command on a database whose ``alembic_version`` names a revision it cannot
    locate. Two things leave one there, and each is handled the way that cannot re-run a migration:

    - ``mistral apps capability remove`` deletes the capability's revision files with the rest of its
      template, so no file has the stamp's ``<branch>`` (``db.revision_id``): the whole branch is
      unknown. Its stamp is set aside, every other branch migrates without it, and its tables stay like
      any table no model declares (``db.schema_filter``), so the capability added back finds its branch
      already applied.
    - An image older than the database (a rollback deploy) has the branch, up to an earlier revision:
      the database is at ``<branch>_0003``, the files stop at ``<branch>_0002``. Setting that stamp
      aside made Alembic see the branch as unapplied and re-run ``<branch>_0001``, which failed on its
      own tables. The branch is stamped at its newest file while the other branches upgrade, then gets
      its ``_0003`` back. A downgrade is refused before it runs: it would undo ``_0002`` under a
      ``_0003`` this image cannot undo.

    A stamp that fits neither stops the migration with a message: one with no ``<branch>_<NNNN>`` id,
    one older than a file on its branch, one beside another stamp of its branch, and one whose newest
    file here has a child (an app's ``db:revision``) that upgrading would move the stamp onto. The
    caller's transaction holds every write, so a failed migration leaves the table as it was.
    """
    if not inspect(connection).has_table("alembic_version"):
        yield
        return
    try:
        known = {script.revision for script in context.script.walk_revisions()}
    except KeyError as missing:
        # An app's own revision (``db:revision`` bases one on every head) still names the removed
        # branch as a parent. That file is the app's, so it is edited by hand, not here.
        raise RuntimeError(
            f"A migration names {missing} as its down_revision, but no file defines it: the capability "
            f"that shipped it was removed. Delete {missing} from that revision's down_revision "
            f"(grep the versions directory for it)."
        ) from missing
    stamped = set(connection.scalars(text("SELECT version_num FROM alembic_version")).all())
    removed, ahead = _place_unknown_revisions(stamped, known, set(context.script.get_heads()))
    if removed:
        logger.warning(
            "Skipping applied revisions no migration file defines, of a branch no file has (a removed "
            "capability's): %s. Their stamps and tables are kept; drop the tables with a hand-written revision "
            "if they are no longer wanted.",
            ", ".join(removed),
        )
        connection.execute(text("DELETE FROM alembic_version WHERE version_num = ANY(:removed)"), {"removed": removed})
    if ahead:
        logger.warning(
            "The database is ahead of these migration files (an older image, such as a rollback): %s. Those "
            "branches count as applied at the newest revision here and keep their stamps.",
            ", ".join(f"{stamp} (files end at {newest})" for stamp, newest in ahead),
        )
        _refuse_downgrades(migration_context, [stamp for stamp, _ in ahead])
    for stamp, newest in ahead:
        _restamp(connection, stamp, newest)
    yield
    for stamp, newest in ahead:
        _restamp(connection, newest, stamp)
    for revision in removed:
        connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:revision)"), {"revision": revision})


def _place_unknown_revisions(
    stamped: set[str], known: set[str], heads: set[str]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Split the stamps no file defines into a removed branch's and an installed branch's.

    Returns the stamps to set aside, and for each stamp of an installed branch the pair (stamp, newest
    revision of its branch here), the revision the branch is stamped at while the others migrate.
    """
    branches: dict[str, dict[int, str]] = {}
    for revision in known:
        if parsed := parse_capability_revision(revision):
            branches.setdefault(parsed.branch, {})[parsed.number] = revision
    removed: list[str] = []
    ahead: list[tuple[str, str]] = []
    for revision in sorted(stamped - known):
        parsed = parse_capability_revision(revision)
        if parsed is None:
            raise RuntimeError(
                f"The database is stamped with revision {revision!r}, which no migration file defines and which "
                f"names no capability branch (<branch>_<NNNN>), so it cannot be told apart from a revision this "
                f"image would apply again. Deploy an image that has {revision!r}, or, if its changes were undone "
                f"by hand, delete it from alembic_version."
            )
        files = branches.get(parsed.branch)
        if not files:
            removed.append(revision)
            continue
        newest = files[max(files)]
        if max(files) >= parsed.number:
            raise RuntimeError(
                f"The database is stamped with {revision!r}, which no migration file defines, but its branch "
                f"has a later file here ({newest!r}): the database and these files took different "
                f"paths. Deploy an image that has {revision!r}, or fix alembic_version by hand."
            )
        siblings = sorted(
            other
            for other in stamped - {revision}
            if (other_parsed := parse_capability_revision(other)) and other_parsed.branch == parsed.branch
        )
        if siblings:
            raise RuntimeError(
                f"The database is stamped with {revision!r}, which no migration file defines, and also with "
                f"{', '.join(siblings)} on the same branch, so the branch has no single revision to count as "
                f"applied. Deploy an image that has {revision!r}, or fix alembic_version by hand."
            )
        if newest not in heads:
            script = context.script.get_revision(newest)
            children = sorted(script.nextrev) if script else []
            raise RuntimeError(
                f"The database is stamped with {revision!r}, which no migration file defines. Its branch ends at "
                f"{newest!r} here, but {', '.join(children)} builds on {newest!r}, so upgrading would move the "
                f"branch's stamp and {revision!r} could not be put back. Deploy an image that has {revision!r}."
            )
        ahead.append((revision, newest))
    return removed, ahead


def _refuse_downgrades(migration_context: MigrationContext, ahead: list[str]) -> None:
    """Make the command stop before its first step if any step goes down.

    Alembic hands the command's plan to ``run_migrations`` as the migration context's step function; it
    is wrapped so the whole plan is listed, and checked, before any step runs.
    """
    plan = migration_context._migrations_fn
    if plan is None:
        return

    def upgrades_only(heads: tuple[str, ...], ctx: MigrationContext) -> list[RevisionStep]:
        steps = list(plan(heads, ctx))
        if any(not step.is_upgrade for step in steps):
            raise RuntimeError(
                f"The database is ahead of these migration files ({', '.join(ahead)}), so a downgrade would undo "
                f"revisions under ones this image cannot undo, and lose their stamps. Downgrade with an image "
                f"that has {', '.join(ahead)}."
            )
        return steps

    migration_context._migrations_fn = upgrades_only


def _restamp(connection: Connection, old: str, new: str) -> None:
    moved = connection.execute(
        text("UPDATE alembic_version SET version_num = :new WHERE version_num = :old"), {"old": old, "new": new}
    )
    if moved.rowcount != 1:
        raise RuntimeError(
            f"alembic_version no longer has {old!r} after migrating, so {new!r} could not be put back in its place."
        )


def run_migrations_offline() -> None:
    context.configure(
        url=env.async_database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
        with unknown_revisions_set_aside(connection, context.get_context()):
            context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_engine(env.async_database_url, poolclass=pool.NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
