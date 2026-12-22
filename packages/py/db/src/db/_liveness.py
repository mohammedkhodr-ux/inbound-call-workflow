"""Discard a pooled connection the server already closed, at checkout and without a round trip.

asyncpg learns that Postgres closed a socket (an idle timeout, a restart, a failover) as soon as the event loop reads
the end of the stream, so ``is_closed()`` answers from memory. The pool then opens a fresh connection instead of handing
out a dead one. A connection dropped without the server saying so is left to ``pool_recycle`` and, for a read, to
``db.reconnect.read_retrying``.
"""

import logging
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DisconnectionError

_log = logging.getLogger(__name__)


def closed_by_server(dbapi_connection: Any) -> bool:
    is_closed = getattr(getattr(dbapi_connection, "driver_connection", None), "is_closed", None)
    return bool(is_closed is not None and is_closed())


def _on_checkout(dbapi_connection: Any, _record: Any, _proxy: Any) -> None:
    if closed_by_server(dbapi_connection):
        _log.warning("db.checkout.discarded_closed")
        raise DisconnectionError("the pooled connection was closed by the server")


def discard_closed_on_checkout(engine: Engine) -> None:
    event.listen(engine, "checkout", _on_checkout)
