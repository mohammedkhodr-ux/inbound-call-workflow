"""The checkout check discards a connection the server closed, without a database."""

from types import SimpleNamespace
from typing import Any

import pytest
from db import _liveness
from sqlalchemy.exc import DisconnectionError


def _connection(closed: bool | None) -> Any:
    if closed is None:
        return SimpleNamespace(driver_connection=SimpleNamespace())
    return SimpleNamespace(driver_connection=SimpleNamespace(is_closed=lambda: closed))


def test_a_connection_asyncpg_knows_is_closed_is_discarded_at_checkout() -> None:
    with pytest.raises(DisconnectionError):
        _liveness._on_checkout(_connection(closed=True), None, None)


def test_an_open_connection_is_handed_out() -> None:
    _liveness._on_checkout(_connection(closed=False), None, None)


@pytest.mark.parametrize("raw", [SimpleNamespace(), SimpleNamespace(driver_connection=None), _connection(None)])
def test_a_driver_that_cannot_say_is_trusted(raw: Any) -> None:
    assert _liveness.closed_by_server(raw) is False
