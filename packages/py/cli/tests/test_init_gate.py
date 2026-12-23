"""The init gate builds its engines with ``db.create_engine``, checked without a database.

The engine's options are captured and the step stopped before it connects.
"""

from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

import pytest
from cli import init_gate
from db import engine


class _Built(Exception):
    """Stops the step once its engine's options are captured."""


@pytest.mark.parametrize(
    "step",
    [
        pytest.param(lambda: init_gate.open_gate(1), id="open_gate"),
        pytest.param(init_gate.opened_revision, id="opened_revision"),
    ],
)
async def test_the_init_gate_engines_hide_bound_parameters(
    step: Callable[[], Awaitable[object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[dict[str, Any]] = []

    def capture(_url: object, **options: Any) -> NoReturn:
        built.append(options)
        raise _Built

    monkeypatch.setattr(engine, "create_async_engine", capture)

    with pytest.raises(_Built):
        await step()
    assert [options.get("hide_parameters") for options in built] == [True]
