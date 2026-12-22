from types import SimpleNamespace
from typing import Any

import pytest
from api.lifespan.shutdown import database as shutdown_database


class _Handle:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_shutdown_stops_the_keep_warm_before_the_engine_is_disposed(monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _Handle()
    seen: list[bool] = []

    async def dispose() -> None:
        seen.append(handle.stopped)

    monkeypatch.setattr(shutdown_database, "dispose_engine", dispose)
    app: Any = SimpleNamespace(state=SimpleNamespace(db_keep_warm=handle))

    await shutdown_database.shutdown(app)

    assert seen == [True]


@pytest.mark.asyncio
async def test_shutdown_without_a_keep_warm_still_disposes_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    disposed: list[bool] = []

    async def dispose() -> None:
        disposed.append(True)

    monkeypatch.setattr(shutdown_database, "dispose_engine", dispose)
    app: Any = SimpleNamespace(state=SimpleNamespace(db_keep_warm=None))

    await shutdown_database.shutdown(app)

    assert disposed == [True]
