"""``describe`` and ``scrub_event`` without a database, on the exception chain SQLAlchemy raises over asyncpg.

``_event`` builds what Sentry sends: the chain a traceback prints, oldest first, each entry named by its
module (none for builtins) and qualified class name.
"""

import copy
import logging
from typing import Any

import pytest
from asyncpg.exceptions import DataError as DriverDataError
from asyncpg.exceptions import NotNullViolationError, UniqueViolationError
from db.redaction import describe, scrub_event
from sqlalchemy.exc import (
    DataError,
    IntegrityError,
    InvalidRequestError,
    NoResultFound,
    PendingRollbackError,
    StatementError,
)

SECRET = "ada@example.com"


def _unique_violation(constraint: str, *, handling: BaseException | None = None) -> IntegrityError:
    """What SQLAlchemy raises when asyncpg reports a duplicate, optionally while ``handling`` another error."""
    # asyncpg builds a server error from the protocol's fields: C is the SQLSTATE, t the table, n the constraint.
    message = f'duplicate key value violates unique constraint "{constraint}" ({SECRET})'
    driver = UniqueViolationError.new({"C": "23505", "M": message, "t": "users", "n": constraint})
    driver.__context__ = handling
    error = IntegrityError("INSERT INTO users (email) VALUES ($1)", (SECRET,), driver)
    error.__cause__ = driver
    return error


def _event(error: BaseException) -> tuple[dict[str, Any], dict[str, Any]]:
    entries, current = [], error
    while current is not None:
        module = type(current).__module__
        entries.append(
            {
                "module": None if module == "builtins" else module,
                "type": type(current).__qualname__,
                "value": str(current),
            }
        )
        current = current.__cause__ if current.__suppress_context__ else current.__context__
    return {"exception": {"values": entries[::-1]}}, {"exc_info": (type(error), error, error.__traceback__)}


def test_describe_keeps_identifiers_and_drops_the_message() -> None:
    assert describe(_unique_violation("users_email_key")) == (
        "IntegrityError sqlstate=23505 table_name=users constraint_name=users_email_key"
    )


@pytest.mark.parametrize("link", ["__cause__", "__context__"])
def test_describe_finds_the_database_error_under_a_plain_wrapper(link: str) -> None:
    wrapper = RuntimeError("could not save the user")
    setattr(wrapper, link, _unique_violation("users_email_key"))
    assert describe(wrapper) == "RuntimeError sqlstate=23505 table_name=users constraint_name=users_email_key"


def test_describe_ignores_a_database_error_hidden_by_from_none() -> None:
    wrapper = RuntimeError("could not save the user")
    wrapper.__context__ = _unique_violation("users_email_key")
    wrapper.__suppress_context__ = True
    assert describe(wrapper) == "RuntimeError"


def test_describe_takes_nothing_from_the_error_it_was_raised_while_handling() -> None:
    handled = NotNullViolationError.new({"C": "23502", "M": "null value in column violates not-null", "c": "email"})
    error = _unique_violation("users_email_key", handling=handled)
    assert describe(error) == "IntegrityError sqlstate=23505 table_name=users constraint_name=users_email_key"


def test_scrub_event_leaves_sqlalchemys_other_errors_alone() -> None:
    for error in (InvalidRequestError("This session is in 'inactive' state"), NoResultFound("No row was found")):
        event, hint = _event(error)
        assert scrub_event(event, hint)["exception"]["values"][0]["value"] == str(error)


def test_scrub_event_rewrites_the_pending_rollback_error_that_repeats_a_failed_flush() -> None:
    error = PendingRollbackError(
        f"This Session's transaction has been rolled back due to a previous exception during flush. "
        f"Original exception was: {_unique_violation('users_email_key')}"
    )
    event, hint = _event(error)

    assert SECRET not in scrub_event(event, hint)["exception"]["values"][0]["value"]
    assert SECRET not in scrub_event(_event(error)[0])["exception"]["values"][0]["value"]


def test_scrub_event_rewrites_an_app_error_raised_from_a_database_error() -> None:
    database = _unique_violation("users_email_key")
    wrapper = RuntimeError(f"could not save the user: {database}")
    wrapper.__cause__ = database
    event, hint = _event(wrapper)

    values = [entry["value"] for entry in scrub_event(event, hint)["exception"]["values"]]

    assert values[-1] == "RuntimeError sqlstate=23505 table_name=users constraint_name=users_email_key"
    assert SECRET not in repr(values)


def test_scrub_event_keeps_an_app_error_a_database_error_was_merely_raised_while_handling() -> None:
    handled = KeyError("cache miss for user 42")
    event, hint = _event(_unique_violation("users_email_key", handling=handled))
    assert scrub_event(event, hint)["exception"]["values"][0]["value"] == str(handled)


def test_scrub_event_describes_each_same_class_error_from_its_own_exception() -> None:
    event, hint = _event(_unique_violation("users_email_key", handling=_unique_violation("users_handle_key")))

    values = [entry["value"] for entry in scrub_event(event, hint)["exception"]["values"]]

    assert values == [
        "UniqueViolationError sqlstate=23505 table_name=users constraint_name=users_handle_key",
        "IntegrityError sqlstate=23505 table_name=users constraint_name=users_handle_key",
        "UniqueViolationError sqlstate=23505 table_name=users constraint_name=users_email_key",
        "IntegrityError sqlstate=23505 table_name=users constraint_name=users_email_key",
    ]


def test_scrub_event_without_a_hint_keeps_only_class_names_once_a_database_error_is_named() -> None:
    event, _ = _event(_unique_violation("users_email_key", handling=ValueError(SECRET)))
    values = [entry["value"] for entry in scrub_event(event)["exception"]["values"]]
    assert values == ["ValueError", "UniqueViolationError", "IntegrityError"]


def test_scrub_event_without_a_hint_leaves_an_event_with_no_database_error_alone() -> None:
    event, _ = _event(InvalidRequestError("This session is in 'inactive' state"))
    assert scrub_event(event)["exception"]["values"][0]["value"] == "This session is in 'inactive' state"


def test_scrub_event_rewrites_a_statement_whose_bind_processor_failed() -> None:
    processor = ValueError(f"not a valid email: {SECRET}")
    error = StatementError(
        f"(builtins.ValueError) {processor}", "INSERT INTO users (email) VALUES ($1)", (SECRET,), processor
    )
    error.__cause__ = processor
    event, hint = _event(error)

    values = [entry["value"] for entry in scrub_event(event, hint)["exception"]["values"]]

    assert values == ["ValueError", "StatementError"]


def test_scrub_event_rewrites_a_database_error_inside_an_exception_group_and_what_wraps_it() -> None:
    codec = ValueError(f"invalid UUID {SECRET!r}")
    driver = DriverDataError.new({"C": "22000", "M": f"invalid input for query argument $1: {SECRET!r}"})
    driver.__cause__ = codec
    error = DataError("SELECT CAST($1 AS uuid)", (SECRET,), driver)
    error.__cause__ = driver
    unrelated = KeyError("cache miss for user 42")
    group = ExceptionGroup(f"query failures: {error}", [error, unrelated])
    wrapper = RuntimeError(f"batch failed: {error}")
    wrapper.__cause__ = group
    # Sentry's order: the wrapper, the group, then each member and what it was raised from, depth first, reversed.
    event = {
        "exception": {
            "values": [
                {"module": None, "type": "KeyError", "value": str(unrelated)},
                {"module": None, "type": "ValueError", "value": str(codec)},
                {"module": "asyncpg.exceptions", "type": "DataError", "value": str(driver)},
                {"module": "sqlalchemy.exc", "type": "DataError", "value": str(error)},
                {"module": None, "type": "ExceptionGroup", "value": str(group)},
                {"module": None, "type": "RuntimeError", "value": str(wrapper)},
            ]
        }
    }

    scrubbed = scrub_event(event, {"exc_info": (RuntimeError, wrapper, None)})

    assert [entry["value"] for entry in scrubbed["exception"]["values"]] == [
        str(unrelated),
        "ValueError",
        "DataError sqlstate=22000",
        "DataError sqlstate=22000",
        "ExceptionGroup sqlstate=22000",
        "RuntimeError sqlstate=22000",
    ]


def test_scrub_event_matches_sentry_sdk_2_listing_a_group_under_the_root_without_its_members() -> None:
    group = ExceptionGroup("query failures", [_unique_violation("users_email_key"), KeyError("cache miss")])
    wrapper = RuntimeError(f"batch failed: {group.exceptions[0]}")
    wrapper.__cause__ = group
    event = {
        "exception": {
            "values": [
                {"module": None, "type": "ExceptionGroup", "value": str(group)},
                {"module": None, "type": "RuntimeError", "value": str(wrapper)},
            ]
        }
    }

    scrubbed = scrub_event(event, {"exc_info": (RuntimeError, wrapper, None)})

    detail = "sqlstate=23505 table_name=users constraint_name=users_email_key"
    assert [entry["value"] for entry in scrubbed["exception"]["values"]] == [
        f"ExceptionGroup {detail}",
        f"RuntimeError {detail}",
    ]


def test_scrub_event_rewrites_the_members_of_an_exception_group_a_statement_was_raised_from() -> None:
    codec_a, codec_b = ValueError(f"not an email: {SECRET}"), ValueError(f"not a name: {SECRET}")
    group = ExceptionGroup(f"bind failures: {codec_a}", [codec_a, codec_b])
    error = StatementError(
        f"(builtins.ExceptionGroup) {group}", "INSERT INTO users (email) VALUES ($1)", (SECRET,), group
    )
    error.__cause__ = group
    # Sentry's order: the statement, the group, then each member, depth first, reversed.
    event = {
        "exception": {
            "values": [
                {"module": None, "type": "ValueError", "value": str(codec_b)},
                {"module": None, "type": "ValueError", "value": str(codec_a)},
                {"module": None, "type": "ExceptionGroup", "value": str(group)},
                {"module": "sqlalchemy.exc", "type": "StatementError", "value": str(error)},
            ]
        }
    }

    scrubbed = scrub_event(event, {"exc_info": (StatementError, error, None)})

    assert [entry["value"] for entry in scrubbed["exception"]["values"]] == [
        "ValueError",
        "ValueError",
        "ExceptionGroup",
        "StatementError",
    ]


def test_scrub_event_falls_back_to_class_names_when_the_live_tree_has_a_database_error_the_entries_do_not_name() -> (
    None
):
    codec = ValueError(f"not an email: {SECRET}")
    error = StatementError(f"(builtins.ValueError) {codec}", "INSERT INTO users (email) VALUES ($1)", (SECRET,), codec)
    wrapper = RuntimeError(f"batch failed: {error}")
    wrapper.__cause__ = ExceptionGroup("batch", [error])
    event = {"exception": {"values": [{"module": None, "type": "RuntimeError", "value": str(wrapper)}]}}

    scrubbed = scrub_event(event, {"exc_info": (RuntimeError, wrapper, None)})

    assert scrubbed["exception"]["values"][0]["value"] == "RuntimeError"


def test_scrub_event_reads_the_exception_of_a_logged_error() -> None:
    wrapper = _hidden_database_error_wrapper()
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, "save failed", None, (RuntimeError, wrapper, None))
    event = {"exception": {"values": [{"module": None, "type": "RuntimeError", "value": str(wrapper)}]}}

    scrubbed = scrub_event(event, {"log_record": record})

    assert scrubbed["exception"]["values"][0]["value"] == "RuntimeError"


def test_scrub_event_rewrites_the_error_text_a_log_line_repeats() -> None:
    error = _unique_violation("users_email_key")
    event, hint = _event(error)
    event["logentry"] = {"message": f"save failed: {error}", "formatted": f"save failed: {error}", "params": []}

    logentry = scrub_event(event, hint)["logentry"]

    detail = "IntegrityError sqlstate=23505 table_name=users constraint_name=users_email_key"
    assert logentry == {"message": f"save failed: {detail}", "formatted": f"save failed: {detail}"}


def test_scrub_event_drops_the_params_of_a_log_line_formatted_from_a_database_error() -> None:
    error = _unique_violation("users_email_key")
    event, hint = _event(error)
    event["logentry"] = {"message": "save failed: %s", "formatted": f"save failed: {error}", "params": [repr(error)]}

    logentry = scrub_event(event, hint)["logentry"]

    assert logentry["message"] == "save failed: %s"
    assert "params" not in logentry
    assert SECRET not in logentry["formatted"]


def test_scrub_event_rewrites_the_error_text_an_earlier_log_breadcrumb_repeats() -> None:
    error = _unique_violation("users_email_key")
    event, hint = _event(error)
    event["breadcrumbs"] = {"values": [{"category": "app", "message": f"retrying: {error}"}, {"message": "started"}]}

    crumbs = scrub_event(event, hint)["breadcrumbs"]["values"]

    detail = "IntegrityError sqlstate=23505 table_name=users constraint_name=users_email_key"
    assert [crumb["message"] for crumb in crumbs] == [f"retrying: {detail}", "started"]


class _Unprintable(RuntimeError):
    def __str__(self) -> str:
        raise ValueError("no text")


def test_scrub_event_rewrites_the_entries_when_an_error_over_a_database_error_cannot_be_printed() -> None:
    wrapper = _Unprintable()
    wrapper.__cause__ = _unique_violation("users_email_key")
    event, _ = _event(wrapper.__cause__)
    event["exception"]["values"].append({"module": __name__, "type": "_Unprintable", "value": "<unprintable>"})
    event["logentry"] = {"message": "save failed", "formatted": "save failed"}

    scrubbed = scrub_event(event, {"exc_info": (_Unprintable, wrapper, None)})

    detail = "sqlstate=23505 table_name=users constraint_name=users_email_key"
    assert scrubbed["exception"]["values"][-1]["value"] == f"_Unprintable {detail}"
    assert scrubbed["logentry"] == {"message": "save failed", "formatted": "save failed"}


def test_scrub_event_rewrites_a_database_error_quoted_with_its_repr() -> None:
    error = _unique_violation("users_email_key")
    event, hint = _event(error)
    event["logentry"] = {"message": "save failed: %r", "formatted": f"save failed: {error!r}", "params": [repr(error)]}

    assert SECRET not in scrub_event(event, hint)["logentry"]["formatted"]


def test_scrub_event_rewrites_a_database_error_a_log_call_was_given_without_exc_info() -> None:
    error = _unique_violation("users_email_key")
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, "save failed: %s", (error,), None)
    event = {"logentry": {"message": "save failed: %s", "formatted": record.getMessage(), "params": [repr(error)]}}

    logentry = scrub_event(event, {"log_record": record})["logentry"]

    detail = "IntegrityError sqlstate=23505 table_name=users constraint_name=users_email_key"
    assert logentry == {"message": "save failed: %s", "formatted": f"save failed: {detail}"}


def test_scrub_event_leaves_the_log_line_of_an_event_with_no_database_error() -> None:
    event, hint = _event(KeyError("cache miss for user 42"))
    event["logentry"] = {"message": "lookup failed: %s", "formatted": "lookup failed: 42", "params": ["42"]}

    assert scrub_event(event, hint)["logentry"]["params"] == ["42"]


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"exception": None},
        {"exception": "not a mapping"},
        {"exception": {"values": None}},
        {"exception": {"values": "not a list"}},
        {"exception": {"values": ["not an entry"]}},
        {"exception": {"values": [{"module": 42, "type": ["IntegrityError"], "value": "kept"}]}},
    ],
)
def test_scrub_event_passes_an_event_with_no_usable_exception_entries(event: dict[str, Any]) -> None:
    assert scrub_event(copy.deepcopy(event)) == event


@pytest.mark.parametrize("hint", [{"exc_info": (ValueError("bad"),)}, ["not a mapping"]])
def test_scrub_event_ignores_a_malformed_hint(hint: Any) -> None:
    event = {"exception": {"values": [{"type": "ValueError", "value": "bad"}]}}

    assert scrub_event(copy.deepcopy(event), hint) == event


def test_scrub_event_recognizes_a_database_error_entry_with_no_module() -> None:
    event = {
        "exception": {
            "values": [
                {"type": "StatementError", "value": f"(builtins.ValueError) {SECRET}"},
                {"type": "ValueError", "value": SECRET},
            ]
        }
    }

    assert [entry["value"] for entry in scrub_event(event)["exception"]["values"]] == ["StatementError", "ValueError"]


@pytest.mark.parametrize("name", ["UniqueViolationError", "InvalidTextRepresentationError", "PostgresError"])
def test_scrub_event_recognizes_an_asyncpg_error_entry_with_no_module(name: str) -> None:
    event = {"exception": {"values": [{"type": name, "value": SECRET}, {"type": "RuntimeError", "value": SECRET}]}}

    assert [entry["value"] for entry in scrub_event(event)["exception"]["values"]] == [name, "RuntimeError"]


@pytest.mark.parametrize("name", ["IntegrityError", "UniqueViolationError"])
def test_scrub_event_recognizes_an_app_subclass_that_keeps_a_database_error_name(name: str) -> None:
    event = {"exception": {"values": [{"module": "app.errors", "type": name, "value": SECRET}]}}

    assert scrub_event(event)["exception"]["values"][0]["value"] == name


def test_scrub_event_leaves_an_app_error_named_only_error() -> None:
    event = {"exception": {"values": [{"module": "app.errors", "type": "Error", "value": "retry 3 of 5"}]}}

    assert scrub_event(event)["exception"]["values"][0]["value"] == "retry 3 of 5"


def test_scrub_event_leaves_an_app_module_that_only_starts_like_a_driver() -> None:
    event = {"exception": {"values": [{"module": "asyncpg_helpers", "type": "RetryError", "value": "retry 3 of 5"}]}}

    assert scrub_event(event)["exception"]["values"][0]["value"] == "retry 3 of 5"


def _hidden_database_error_wrapper() -> RuntimeError:
    wrapper = RuntimeError(f"could not save the user: {SECRET}")
    wrapper.__context__ = _unique_violation("users_email_key")
    wrapper.__suppress_context__ = True
    return wrapper


def test_scrub_event_rewrites_an_app_error_that_hides_a_database_error_with_from_none() -> None:
    wrapper = _hidden_database_error_wrapper()
    event = {"exception": {"values": [{"module": None, "type": "RuntimeError", "value": str(wrapper)}]}}

    scrubbed = scrub_event(event, {"exc_info": (RuntimeError, wrapper, None)})

    assert scrubbed["exception"]["values"][0]["value"] == "RuntimeError"


def test_scrub_event_keeps_class_names_for_a_from_none_wrapper_when_the_entries_do_not_match_the_live_tree() -> None:
    wrapper = _hidden_database_error_wrapper()
    entry = {"module": None, "type": "RuntimeError", "value": str(wrapper)}

    scrubbed = scrub_event(
        {"exception": {"values": [dict(entry), dict(entry)]}}, {"exc_info": (RuntimeError, wrapper, None)}
    )

    assert [e["value"] for e in scrubbed["exception"]["values"]] == ["RuntimeError", "RuntimeError"]
