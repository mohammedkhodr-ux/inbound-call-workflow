"""Internal wrap-up reconciler entrypoint; deliberately no HTTP/public listener.

Production wiring goes through :func:`build_production_reconciler`, which composes the
reconciler with Task 10 notification dispatch: dispatch runs after Genesys disposition
delivery and before outbox completion, terminal delivery states persist, and unsettled
(pending/read-back-review) channels follow the bounded retry and failed/review rules without
blind resend. Pass the built reconciler to :func:`main` or register it with
``configure_reconciler``.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from dda_call_center.adapters.base import GenesysGateway, NotificationGateway
from dda_call_center.models import ReconcileResult
from dda_call_center.services.notifications import (
    SessionNotificationStore,
    build_notification_service,
)
from dda_call_center.services.reconciler import (
    WorkflowExecutionGateway,
    WrapupReconciler,
    get_configured_reconciler,
)
from env.dda_call_center import Settings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class Reconciler(Protocol):
    async def reconcile_once(self) -> ReconcileResult: ...


def build_production_reconciler(
    sessions: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    executions: WorkflowExecutionGateway,
    genesys: GenesysGateway,
    email: NotificationGateway,
    sms: NotificationGateway,
    now: Callable[[], datetime] | None = None,
) -> WrapupReconciler:
    """Compose the production reconciler with notification dispatch wired in.

    Fails closed at wiring time when `settings.survey_base_url` is unset or relative, so a
    misconfigured deployment cannot start a reconciler that would emit broken survey links.
    """

    notifications = build_notification_service(
        settings, SessionNotificationStore(sessions), email, sms
    )
    return WrapupReconciler(
        sessions,
        executions=executions,
        genesys=genesys,
        now=now or (lambda: datetime.now(UTC)),
        notifications=notifications,
    )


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
