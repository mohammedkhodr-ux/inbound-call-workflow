"""Internal wrap-up reconciler entrypoint; deliberately no HTTP/public listener.

The executable production startup is :func:`main` with no argument: it constructs the
reconciler from the environment through :func:`build_production_reconciler_from_env`, which
composes :func:`build_production_reconciler` with the production gateways — Genesys
disposition delivery, then Task 10 notification dispatch, then outbox completion. Missing
production configuration fails closed with a value-free error before the loop starts.
Passing a reconciler to :func:`main` or :func:`run_reconciler` is the explicit test-injection
path and skips production composition entirely.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from db import get_session_maker
from dda_call_center.adapters.base import GenesysGateway, NotificationGateway
from dda_call_center.adapters.genesys import GenesysAdapter
from dda_call_center.adapters.notifications import NotificationAdapter
from dda_call_center.models import ReconcileResult
from dda_call_center.services.notifications import (
    SessionNotificationStore,
    build_notification_service,
)
from dda_call_center.services.reconciler import (
    MistralWorkflowExecutionGateway,
    WorkflowExecutionGateway,
    WrapupReconciler,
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


def build_production_reconciler_from_env(
    *,
    settings: Settings | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    executions: WorkflowExecutionGateway | None = None,
    genesys: GenesysGateway | None = None,
    email: NotificationGateway | None = None,
    sms: NotificationGateway | None = None,
    now: Callable[[], datetime] | None = None,
) -> WrapupReconciler:
    """Executable production composition: construct the reconciler from the environment.

    This is the path :func:`main` takes with no injection. Every collaborator defaults to its
    production implementation derived from `settings`; tests inject synthetic factories through
    this same path. Missing configuration — an unset `SURVEY_BASE_URL` or missing provider
    credentials — fails closed with a value-free error before any loop starts.
    """

    selected_settings = settings if settings is not None else Settings.from_env()
    selected_sessions = sessions if sessions is not None else get_session_maker()
    selected_executions = (
        executions if executions is not None else MistralWorkflowExecutionGateway()
    )
    selected_genesys = (
        genesys if genesys is not None else GenesysAdapter.from_settings(selected_settings)
    )
    selected_email = email
    selected_sms = sms
    if selected_email is None or selected_sms is None:
        default_notifications = NotificationAdapter.from_settings(selected_settings)
        if selected_email is None:
            selected_email = default_notifications
        if selected_sms is None:
            selected_sms = default_notifications
    return build_production_reconciler(
        selected_sessions,
        settings=selected_settings,
        executions=selected_executions,
        genesys=selected_genesys,
        email=selected_email,
        sms=selected_sms,
        now=now,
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
    reconciler: Reconciler | None = None,
    *,
    poll_interval_seconds: float = 1.0,
) -> None:
    """Executable production startup for the internal reconciler.

    With no argument, constructs the production reconciler from the environment through
    :func:`build_production_reconciler_from_env` — the composition factory that wires Genesys
    delivery, notification dispatch, and outbox completion — and fails closed with a
    value-free error when production configuration is missing. Passing `reconciler` is the
    explicit test-injection path and skips production composition entirely.
    """

    if poll_interval_seconds < 0:
        raise ValueError("invalid reconciler poll interval")
    selected = (
        reconciler if reconciler is not None else build_production_reconciler_from_env()
    )
    while True:
        result = await selected.reconcile_once()
        if result.state == "empty":
            await asyncio.sleep(poll_interval_seconds)


if __name__ == "__main__":
    asyncio.run(main())
