"""When a read is run again on a fresh connection, and when it never is, without a database.

The statement counts that feed the decision come from engine events, so the live-Postgres suite
(``test_read_reconnect_pg.py``) covers them; here the rule is tested against its inputs.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from asyncpg.exceptions import ConnectionDoesNotExistError, InterfaceError
from db import reconnect
from db.reconnect import ReadOnlyRequestMiddleware, UnitStatements, read_only_request, read_retrying, retryable
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import create_async_engine


def _lost() -> DBAPIError:
    error = DBAPIError("SELECT 1", None, ConnectionDoesNotExistError("connection was closed in the middle"))
    error.connection_invalidated = True
    return error


@pytest.mark.parametrize(
    ("error", "lost"),
    [
        pytest.param(_lost(), True, id="invalidated_by_sqlalchemy"),
        pytest.param(ConnectionDoesNotExistError("gone"), True, id="asyncpg_connection_gone"),
        pytest.param(InterfaceError("cannot perform operation: connection is closed"), True, id="asyncpg_closed"),
        pytest.param(InterfaceError("another operation is in progress"), False, id="asyncpg_other_interface_error"),
        pytest.param(OperationalError("SELECT 1", None, Exception("syntax")), False, id="an_ordinary_db_error"),
        pytest.param(ValueError("not a database error"), False, id="not_a_db_error"),
    ],
)
def test_only_a_lost_connection_counts_as_lost(error: BaseException, lost: bool) -> None:
    assert reconnect.connection_lost(error) is lost


@pytest.mark.parametrize(
    ("unit", "retried"),
    [
        pytest.param(UnitStatements(completed=0, first_verb="SELECT"), True, id="first_select_failed"),
        pytest.param(UnitStatements(completed=1, first_verb="SELECT"), False, id="a_statement_already_completed"),
        pytest.param(UnitStatements(completed=0, first_verb="INSERT"), False, id="a_write_first"),
        pytest.param(UnitStatements(completed=0, first_verb=""), False, id="no_statement_sent"),
        pytest.param(
            UnitStatements(completed=0, first_verb="SELECT", started=2), False, id="a_later_statement_was_lost"
        ),
    ],
)
def test_the_retry_rule_needs_a_first_select_that_failed_on_a_lost_connection(
    unit: UnitStatements, retried: bool
) -> None:
    assert retryable(_lost(), unit) is retried


@pytest.fixture
def engine() -> Any:
    return create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:1/db")


def _attempt(outcomes: list[BaseException | str], first_verb: str = "SELECT") -> Callable[[], Awaitable[str]]:
    calls = iter(outcomes)

    async def attempt() -> str:
        unit = reconnect._UNIT.get()
        if unit is not None:
            unit.first_verb = first_verb
        outcome = next(calls)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return attempt


async def test_a_read_runs_once_more_on_a_fresh_connection(engine: Any) -> None:
    attempt = _attempt([_lost(), "rows"])
    with read_only_request():
        assert await read_retrying(attempt, engine=engine) == "rows"


async def test_a_read_that_fails_again_raises_the_second_error(engine: Any) -> None:
    second = _lost()
    with read_only_request(), pytest.raises(DBAPIError) as raised:
        await read_retrying(_attempt([_lost(), second]), engine=engine)
    assert raised.value is second


async def test_outside_a_read_only_request_the_attempt_runs_once(engine: Any) -> None:
    calls: list[int] = []

    async def attempt() -> str:
        calls.append(1)
        raise _lost()

    with pytest.raises(DBAPIError):
        await read_retrying(attempt, engine=engine)
    assert calls == [1]


@pytest.mark.parametrize(("method", "marked"), [("GET", True), ("HEAD", True), ("OPTIONS", True), ("POST", False)])
async def test_only_get_head_and_options_requests_are_read_only(method: str, marked: bool) -> None:
    seen: list[bool] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(reconnect.in_read_only_request())

    await ReadOnlyRequestMiddleware(app)({"type": "http", "method": method}, None, None)
    assert seen == [marked]
    assert reconnect.in_read_only_request() is False
