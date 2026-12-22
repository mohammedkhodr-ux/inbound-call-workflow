"""A failed statement never carries its bound values into the exception text, against a live Postgres.

SQLAlchemy prints ``[parameters: ...]`` in a ``DBAPIError``; from there the values reach logs and
Sentry. Every engine the capability creates is built with ``db.create_engine``, which sets
``hide_parameters=True`` so that line is replaced.

Runs under the contract gate -- ``RUN_PG_CONTRACT=1`` plus a reachable ``DATABASE_URL``.
"""

import os
from collections.abc import AsyncIterator, Callable

import pytest
from db import create_engine, engine
from env.db import env
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

SECRET = "candidate-ada@example.com"
FAILING = text("SELECT :value FROM table_that_does_not_exist")


@pytest.fixture
async def fresh_engines() -> AsyncIterator[None]:
    await engine.dispose_engine()
    yield
    await engine.dispose_engine()


@pytest.mark.usefixtures("fresh_engines")
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(engine.get_engine, id="app"),
        pytest.param(engine._get_readiness_engine, id="readiness"),
        pytest.param(lambda: create_engine(env.async_database_url, poolclass=NullPool), id="create_engine"),
    ],
)
async def test_a_failed_statement_hides_its_bound_value(build: Callable[[], AsyncEngine]) -> None:
    database = build()
    try:
        async with database.connect() as connection:
            with pytest.raises(DBAPIError) as caught:
                await connection.execute(FAILING, {"value": SECRET})
    finally:
        await database.dispose()
    assert "table_that_does_not_exist" in str(caught.value)
    assert "hidden due to hide_parameters" in str(caught.value)
    assert SECRET not in str(caught.value)
