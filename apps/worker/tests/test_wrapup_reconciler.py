"""Internal reconciler entrypoint runs finite work without opening a listener."""

import socket

import pytest
from dda_call_center.models import ReconcileResult
from worker.entrypoints.reconciler import run_reconciler


class FakeReconciler:
    def __init__(self) -> None:
        self.calls = 0

    async def reconcile_once(self) -> ReconcileResult:
        self.calls += 1
        return ReconcileResult(state="empty" if self.calls < 3 else "completed")


@pytest.mark.asyncio
async def test_entrypoint_runs_bounded_iterations_without_public_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("the internal reconciler must not open a socket listener")

    monkeypatch.setattr(socket.socket, "bind", _forbidden)
    monkeypatch.setattr(socket.socket, "listen", _forbidden)
    reconciler = FakeReconciler()

    results = await run_reconciler(reconciler, iterations=3, poll_interval_seconds=0)

    assert reconciler.calls == 3
    assert [result.state for result in results] == ["empty", "empty", "completed"]
