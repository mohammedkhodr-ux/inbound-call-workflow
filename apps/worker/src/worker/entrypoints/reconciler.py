"""Internal wrap-up reconciler entrypoint; deliberately no HTTP/public listener."""

import asyncio
from typing import Protocol

from dda_call_center.models import ReconcileResult
from dda_call_center.services.reconciler import (
    WrapupReconciler,
    get_configured_reconciler,
)


class Reconciler(Protocol):
    async def reconcile_once(self) -> ReconcileResult: ...


async def run_reconciler(
    reconciler: Reconciler,
    *,
    iterations: int = 1,
    poll_interval_seconds: float = 1.0,
) -> list[ReconcileResult]:
    """Run a bounded batch, which also makes internal recovery deterministic to test."""

    if iterations < 1 or poll_interval_seconds < 0:
        raise ValueError("invalid reconciler batch configuration")
    results: list[ReconcileResult] = []
    for index in range(iterations):
        result = await reconciler.reconcile_once()
        results.append(result)
        if index + 1 < iterations and result.state == "empty":
            await asyncio.sleep(poll_interval_seconds)
    return results


async def main(
    reconciler: WrapupReconciler | None = None,
    *,
    poll_interval_seconds: float = 1.0,
) -> None:
    if poll_interval_seconds < 0:
        raise ValueError("invalid reconciler poll interval")
    selected = reconciler or get_configured_reconciler()
    while True:
        result = await selected.reconcile_once()
        if result.state == "empty":
            await asyncio.sleep(poll_interval_seconds)


if __name__ == "__main__":
    asyncio.run(main())
