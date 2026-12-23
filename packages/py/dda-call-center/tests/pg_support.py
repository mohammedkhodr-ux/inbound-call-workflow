"""Disposable Postgres fixtures shared by Task 9 recovery tests."""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import db.models  # noqa: F401
import env.db
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from db import create_engine
from dda_call_center.models import CallCreate, CallRecord
from dda_call_center.repositories import CallRepository
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

DB_PROJECT = Path(__file__).resolve().parents[2] / "db"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"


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
        pytest.skip(f"{TEST_DATABASE_URL} is not set; skipping live-Postgres recovery tests")
    name = f"dda_recovery_{uuid.uuid4().hex[:12]}"
    asyncio.run(_admin(base_url, f'CREATE DATABASE "{name}"'))
    url = make_url(base_url).set(database=name).render_as_string(hide_password=False)
    config = Config(str(DB_PROJECT / "alembic.ini"))
    config.set_main_option("script_location", str(DB_PROJECT / "src" / "db" / "migrations"))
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
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def create_call(
    sessions: async_sessionmaker[AsyncSession],
    *,
    session_id: str | None = None,
) -> CallRecord:
    async with sessions() as session:
        return await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-conversation-{uuid.uuid4().hex}",
                mistral_session_id=session_id or f"synthetic-session-{uuid.uuid4().hex}",
                language="en",
                state="ended",
            )
        )
