"""Value-free text for database errors, and a Sentry ``before_send`` hook built on it.

Postgres quotes the input it rejected in its own message (``invalid input syntax for type uuid: "<value>"``),
asyncpg quotes a bound value it could not encode (``invalid input for query argument $1: '<value>'``), and
SQLAlchemy carries both into ``str(error)`` even when the engine hides its parameters. ``describe`` keeps what
identifies the failure and is never a value: the exception class, the SQLSTATE, and the schema, table, column
and constraint names.

A database error is a SQLAlchemy ``StatementError`` (``DBAPIError`` and its subclasses, or a statement whose bind
processor failed), an asyncpg error, or an exception one of them was raised from (the driver adapter's error, the
codec's ``ValueError``). SQLAlchemy's other errors (``InvalidRequestError``, ``NoResultFound``) quote no values and
keep their messages.

``scrub_event`` rewrites them inside a Sentry event, and with them any exception a database error is under (an app
error raised from one, or a group holding one, often quotes its text). It needs no Sentry import: an app wires it as
``sentry_sdk.init(before_send=scrub_event)``, or calls it from its own hook. The event's log line and breadcrumbs
lose the same text, for an error the event carries or the log call was given. Not covered: stack frame variables,
``extra``, other errors' text in breadcrumbs, and a log line that formats an error it was not given (an f-string with
no ``exc_info``): log ``describe(error)`` there instead.
"""

from collections.abc import Callable, Iterable, Iterator
from typing import Any

import asyncpg
from sqlalchemy.exc import PendingRollbackError, StatementError

_DATABASE_ERRORS = (StatementError, PendingRollbackError, asyncpg.PostgresError, asyncpg.InterfaceError)
_ASYNCPG_ERROR_NAMES = frozenset(
    name
    for name, value in vars(asyncpg.exceptions).items()
    if isinstance(value, type) and issubclass(value, (asyncpg.PostgresError, asyncpg.InterfaceError))
)
# How a Sentry event names those errors, for an entry with no live exception to check: SQLAlchemy's
# StatementError and PendingRollbackError, then PEP 249's exception names, which its DBAPIError family
# and the asyncpg adapter's classes take.
_STATEMENT_ERROR_NAMES = frozenset(
    {
        "StatementError",
        "PendingRollbackError",
        "DBAPIError",
        "Error",
        "InterfaceError",
        "DatabaseError",
        "DataError",
        "OperationalError",
        "IntegrityError",
        "InternalError",
        "ProgrammingError",
        "NotSupportedError",
    }
)
_FIELDS = ("sqlstate", "schema_name", "table_name", "column_name", "constraint_name")


def _walk(
    error: BaseException | None, step: Callable[[BaseException], Iterable[BaseException | None]]
) -> Iterator[BaseException]:
    """``error``, then each exception ``step`` leads to, depth first."""
    seen: set[int] = set()
    stack = [error]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        stack.extend(reversed(tuple(step(current))))


def _shown_under(error: BaseException) -> tuple[BaseException | None]:
    """The exception a traceback, and Sentry, shows under ``error``."""
    return (error.__cause__ if error.__suppress_context__ else error.__context__,)


def _raised_from(error: BaseException) -> tuple[BaseException | None, ...]:
    """What ``error`` was raised from: its cause, and a group's members."""
    return (error.__cause__, *(error.exceptions if isinstance(error, BaseExceptionGroup) else ()))


def _in_sentry_event(error: BaseException) -> tuple[BaseException | None, ...]:
    """What Sentry lists after ``error``: the exception shown under it, then a group's members."""
    return (*_shown_under(error), *(error.exceptions if isinstance(error, BaseExceptionGroup) else ()))


def _database_errors(errors: Iterable[BaseException]) -> set[int]:
    return {
        id(source) for error in errors if isinstance(error, _DATABASE_ERRORS) for source in _walk(error, _raised_from)
    }


def _failure_under(error: BaseException) -> BaseException | None:
    """The first database error at or under ``error`` in Sentry's order: shown under it, or a group's member."""
    return next((e for e in _walk(error, _in_sentry_event) if isinstance(e, _DATABASE_ERRORS)), None)


def _over_a_database_error(error: BaseException) -> bool:
    """Whether a database error is anywhere under ``error``, hidden by ``from None`` or not.

    Only for the decision to scrub: ``describe`` still takes nothing from a hidden error, and over-scrubbing is the
    safe direction.
    """
    return any(
        isinstance(e, _DATABASE_ERRORS)
        for e in _walk(
            error, lambda e: (e.__cause__, e.__context__, *(e.exceptions if isinstance(e, BaseExceptionGroup) else ()))
        )
    )


def describe(error: BaseException) -> str:
    """``error``'s class, then the SQLSTATE and schema names of the first database error under it.

    Never a message or detail. The fields come from that database error and what it was raised from, so neither
    an error it was merely raised while handling nor one hidden by ``raise ... from None`` lends it anything.
    """
    fields: dict[str, str] = {}
    for source in _walk(_failure_under(error), _raised_from):
        for name in _FIELDS:
            value = getattr(source, name, None)
            if isinstance(value, str) and value:
                fields.setdefault(name, value)
    return " ".join([type(error).__qualname__, *(f"{name}={value}" for name, value in fields.items())])


def _sentry_name(error: BaseException) -> tuple[str | None, str]:
    module = type(error).__module__
    return (None if module == "builtins" else module, type(error).__qualname__)


def _names_a_database_error(entry: dict[str, Any]) -> bool:
    """Matched by name in any module too: an app subclass that keeps a database error's name, or a driver this
    does not know, is scrubbed rather than missed. Only ``Error``, too generic alone, needs the driver package."""
    module, name = _text(entry.get("module")), _text(entry.get("type")).rpartition(".")[2]
    if _in_package(module, "asyncpg"):
        return True
    names = _STATEMENT_ERROR_NAMES if _in_package(module, "sqlalchemy") else _STATEMENT_ERROR_NAMES - {"Error"}
    return name in names or name in _ASYNCPG_ERROR_NAMES


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _in_package(module: str, package: str) -> bool:
    return module == package or module.startswith(f"{package}.")


def _exc_info(hint: dict[str, Any]) -> tuple[Any, BaseException, Any] | None:
    """Sentry's logging integration passes a logged error under ``log_record`` instead of ``exc_info``."""
    exc_info = hint.get("exc_info") or getattr(hint.get("log_record"), "exc_info", None)
    usable = isinstance(exc_info, tuple) and len(exc_info) > 1 and isinstance(exc_info[1], BaseException)
    return exc_info if usable else None


def _sentry_orders(error: BaseException) -> Iterator[list[BaseException]]:
    """How sentry-sdk lists ``error`` and what is under it, reversed: 3.x expands every exception group, 2.x only one
    it captured as the root, listing a group further down without its members."""
    yield list(_walk(error, _in_sentry_event))[::-1]
    if not isinstance(error, BaseExceptionGroup):
        yield list(_walk(error, _shown_under))[::-1]


def _rewrite(entry: dict[str, Any], value: str, rewritten: list[tuple[str, str]]) -> None:
    if (old := entry.get("value")) and isinstance(old, str) and old != value:
        rewritten.append((old, value))
    entry["value"] = value


def _quoted(error: BaseException) -> Iterator[str]:
    """How a log line quotes ``error`` (``%s``, ``%r``), skipping a form that fails: a log call using it fails too."""
    for form in (str, repr):
        try:
            yield form(error)
        except Exception:
            continue


def _described(errors: list[BaseException]) -> dict[int, str]:
    """``describe``'s text for each error that is a database error, was raised from one or has one under it."""
    database = _database_errors(errors)
    return {id(error): describe(error) for error in errors if id(error) in database or _over_a_database_error(error)}


def _quotes(errors: list[BaseException], texts: dict[int, str]) -> list[tuple[str, str]]:
    return [(quoted, texts[id(error)]) for error in errors if id(error) in texts for quoted in _quoted(error)]


def _logged_errors(hint: dict[str, Any]) -> list[BaseException]:
    """The errors a log call was given as arguments (``logger.error("failed: %s", error)``), and what is under them."""
    args = getattr(hint.get("log_record"), "args", None)
    values = args.values() if isinstance(args, dict) else args if isinstance(args, tuple) else ()
    return [error for arg in values if isinstance(arg, BaseException) for error in _walk(arg, _in_sentry_event)]


def _replaced(text: str, rewritten: list[tuple[str, str]]) -> str:
    for old, new in sorted(rewritten, key=lambda pair: -len(pair[0])):
        text = text.replace(old, new) if old else text
    return text


def _scrub_log_lines(event: dict[str, Any], rewritten: list[tuple[str, str]]) -> None:
    """``logger.exception(f"failed: {error}")`` repeats a database error's message in the event's log line, and an
    earlier log call of the same error in a breadcrumb: replace it there too, even for an error sentry-sdk does not
    list, and drop the log line's ``params``, which hold the error's ``repr``."""
    if not rewritten:
        return
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for key in ("message", "formatted"):
            if isinstance(text := logentry.get(key), str):
                logentry[key] = _replaced(text, rewritten)
        logentry.pop("params", None)
    breadcrumbs = event.get("breadcrumbs")
    crumbs = breadcrumbs.get("values") if isinstance(breadcrumbs, dict) else None
    for crumb in crumbs if isinstance(crumbs, list) else []:
        if isinstance(crumb, dict) and isinstance(text := crumb.get("message"), str):
            crumb["message"] = _replaced(text, rewritten)


def scrub_event(event: dict[str, Any], hint: dict[str, Any] | None = None) -> dict[str, Any]:
    """Rewrite every database error in a Sentry ``event``, and any exception over one, to ``describe``'s text.

    Sentry lists the live exception in ``hint["exc_info"]`` and what is under it, depth first, then reverses the list.
    When the event's entries name those exceptions one for one, an entry is rewritten from its own exception if it is
    a database error, was raised from one or has one under it; the others are left alone. Otherwise, as without a
    hint, nothing tells which entries a database error was raised from: once one entry names a database error class,
    or the live exception has one under it, every entry keeps only its class name.
    """
    exception = event.get("exception")
    values = exception.get("values") if isinstance(exception, dict) else None
    entries = [entry for entry in values if isinstance(entry, dict)] if isinstance(values, list) else []
    hint = hint if isinstance(hint, dict) else {}
    exc_info = _exc_info(hint)
    tree = list(_walk(exc_info[1], _in_sentry_event)) if exc_info else []
    texts = _described(tree)
    names = [(entry.get("module"), entry.get("type")) for entry in entries]
    orders = _sentry_orders(exc_info[1]) if exc_info else iter(())
    live = next((order for order in orders if [_sentry_name(error) for error in order] == names), None)
    logged = _logged_errors(hint)
    rewritten = [*_quotes(tree, texts), *_quotes(logged, _described(logged))]
    if live is not None:
        for entry, error in zip(entries, live, strict=True):
            if id(error) in texts:
                _rewrite(entry, texts[id(error)], rewritten)
    elif texts or any(_names_a_database_error(entry) for entry in entries):
        for entry in entries:
            _rewrite(entry, _text(entry.get("type")), rewritten)
    _scrub_log_lines(event, rewritten)
    return event
