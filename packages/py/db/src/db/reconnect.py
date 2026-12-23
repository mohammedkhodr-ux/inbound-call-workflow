"""A read whose pooled connection the network dropped runs once more on a fresh connection.

Only a read is retried, and only when nothing ran on the dead connection: the unit of work must have failed on its
very first statement, that statement must be a SELECT, and the error must say the connection is gone. A transaction
that never committed leaves nothing behind, so the second attempt is the first one that reaches Postgres. A write is
never retried, nor is a SELECT INTO or a nextval or setval call, nor a SELECT whose text names one of those words.

``read_retrying`` retries inside a read-only request only (``read_only_request()``, or ``ReadOnlyRequestMiddleware``
for GET, HEAD and OPTIONS); anywhere else it runs its attempt once.
"""

import logging
import re
from collections.abc import Awaitable, Callable, Generator, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from . import _statements

_log = logging.getLogger(__name__)

READS = frozenset({"GET", "HEAD", "OPTIONS"})

_READ_ONLY_REQUEST: ContextVar[bool] = ContextVar("db_read_only_request", default=False)


@dataclass
class UnitStatements:
    """What the current attempt sent: how many statements started and completed, and the first statement's verb."""

    completed: int = 0
    first_verb: str = ""
    started: int = 0


_UNIT: ContextVar[UnitStatements | None] = ContextVar("db_unit_statements", default=None)


@contextmanager
def read_only_request() -> Generator[None]:
    bound = _READ_ONLY_REQUEST.set(True)
    try:
        yield
    finally:
        _READ_ONLY_REQUEST.reset(bound)


def in_read_only_request() -> bool:
    return _READ_ONLY_REQUEST.get()


class ReadOnlyRequestMiddleware:
    """Pure ASGI middleware: marks every GET, HEAD and OPTIONS request read-only for ``read_retrying``.

    Add it with ``app.add_middleware(ReadOnlyRequestMiddleware)``.
    """

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("method") in READS:
            with read_only_request():
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


# SELECT INTO writes a table; nextval and setval move a sequence and dblink writes elsewhere, which no rollback
# undoes. The raw text is searched, literals, quoted names and comments included: a read that only mentions one of
# these words is not retried, which is the safe side, and no quoting rule (E-strings, dollar quotes, quoted function
# names) can hide a write.
_WRITES = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|INTO|NEXTVAL|SETVAL|DBLINK\w*)\b", re.IGNORECASE)


def _before_execute(
    _conn: object, _cursor: object, statement: str, _parameters: object, context: Any, _executemany: object
) -> None:
    unit = _UNIT.get()
    if unit is None:
        return
    unit.started += 1
    if not unit.first_verb:
        verb = _statements.operation_name(context, statement)
        # The shared classifier ignores what sits inside parentheses, where a data-modifying CTE hides its write.
        unit.first_verb = "OTHER" if verb == "SELECT" and _WRITES.search(statement) else verb


def _after_execute(*_args: object) -> None:
    unit = _UNIT.get()
    if unit is not None:
        unit.completed += 1


def _watch(engine: AsyncEngine) -> None:
    sync = engine.sync_engine
    if not event.contains(sync, "after_cursor_execute", _after_execute):
        event.listen(sync, "before_cursor_execute", _before_execute)
        event.listen(sync, "after_cursor_execute", _after_execute)


def connection_lost(error: BaseException) -> bool:
    from asyncpg.exceptions import ConnectionDoesNotExistError, InterfaceError

    if isinstance(error, DBAPIError) and error.connection_invalidated:
        return True
    cause = getattr(error, "orig", None) or error
    cause = getattr(cause, "__cause__", None) or cause
    if isinstance(cause, ConnectionDoesNotExistError):
        return True
    return isinstance(cause, InterfaceError) and "closed" in str(cause)


def retryable(error: BaseException, unit: UnitStatements) -> bool:
    return unit.started <= 1 and unit.completed == 0 and unit.first_verb == "SELECT" and connection_lost(error)


async def read_retrying[T](attempt: Callable[[], Awaitable[T]], *, engine: AsyncEngine | None = None) -> T:
    """``attempt``, a read-only unit of work, run once more on a fresh connection when the first one was dead.

    Inside another ``read_retrying`` attempt it only runs: the outer call keeps the statement history, so it never
    repeats an attempt that already completed a statement.
    """
    if not in_read_only_request():
        return await attempt()
    from .engine import get_engine

    if _UNIT.get() is not None:
        return await attempt()
    _watch(engine or get_engine())
    unit = UnitStatements()
    bound = _UNIT.set(unit)
    try:
        return await _run_once_more_if_lost(attempt, unit)
    finally:
        _UNIT.reset(bound)


async def _run_once_more_if_lost[T](attempt: Callable[[], Awaitable[T]], unit: UnitStatements) -> T:
    try:
        return await attempt()
    except Exception as error:
        if not retryable(error, unit):
            raise
        _log.warning("db.read.retried_on_fresh_connection: %s", type(error).__name__)
    return await attempt()
