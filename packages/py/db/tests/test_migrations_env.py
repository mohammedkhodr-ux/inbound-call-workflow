"""Alembic's ``env.py`` builds its engine with ``db.create_engine``, checked without a database.

The engine's options are captured and the run stopped before it connects.
"""

from pathlib import Path
from typing import Any, NoReturn

import pytest
from alembic import command
from alembic.config import Config
from db import engine

PROJECT = Path(__file__).resolve().parents[1]


class _Built(Exception):
    """Stops the migration once its engine's options are captured."""


def test_the_migration_engine_hides_bound_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[dict[str, Any]] = []

    def capture(_url: object, **options: Any) -> NoReturn:
        built.append(options)
        raise _Built

    monkeypatch.setattr(engine, "create_async_engine", capture)
    config = Config(str(PROJECT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT / "src" / "db" / "migrations"))
    config.set_main_option("prepend_sys_path", str(PROJECT / "src"))

    with pytest.raises(_Built):
        command.upgrade(config, "heads")
    assert [options.get("hide_parameters") for options in built] == [True]
