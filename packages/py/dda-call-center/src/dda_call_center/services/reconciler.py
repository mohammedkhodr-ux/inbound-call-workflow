"""Internal crash reconciler for durable wrap-up and Genesys delivery."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from dda_call_center.adapters.base import GenesysGateway
from dda_call_center.models import (
    DeliveryResult,
    GenesysDisposition,
    NotificationRecord,
    ReconcileResult,
    WorkflowExecution,
    WrapupInput,
    WrapupOutboxClaim,
    WrapupResult,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.notifications import (
    NOTIFICATION_CHANNELS,
    TERMINAL_DELIVERY_STATES,
    NotificationRepository,
    notification_key,
)
from dda_call_center.services.outbox import (
    StaleClaimError,
    WrapupOutboxRepository,
)
from dda_call_center.services.wrapup import (
    WRAPUP_WORKFLOW_NAME,
    NotificationDispatcher,
    get_configured_notification_dispatcher,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_RUNNING_STATES = frozenset({"RUNNING", "RETRYING_AFTER_ERROR"})
_DELIVERED_STATES = frozenset({"sent", "delivered", "completed"})
_FAILURE_REASON = "wrap-up delivery failed; review required"


class ReconcilerConfigurationError(RuntimeError):
    pass


class WorkflowExecutionLookupError(RuntimeError):
    pass


class WorkflowExecutionGateway(Protocol):
    async def get_execution(self, execution_id: str) -> WorkflowExecution | None: ...

    async def start_execution(
        self,
        *,
        workflow_identifier: str,
        input: dict[str, Any],
        execution_id: str,
    ) -> WorkflowExecution: ...


def _execution_status(value: Any) -> str:
    raw = getattr(value, "value", value)
    return str(raw).rsplit(".", 1)[-1].upper()


def _execution_result(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        decoded = json.loads(value)
        return decoded if isinstance(decoded, dict) else None
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else None
    return None


def _map_execution(execution: Any) -> WorkflowExecution:
    return WorkflowExecution(
        execution_id=str(execution.execution_id),
        status=_execution_status(execution.status),
        result=_execution_result(getattr(execution, "result", None)),
    )


class MistralWorkflowExecutionGateway:
    """Real workflow client boundary; all calls remain outside Temporal workflow code."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client

    async def _get_client(self) -> Any:
        if self._client is None:
            from mistralai_capabilities.workflows.client import get_client

            self._client = await get_client()
        return self._client

    async def get_execution(self, execution_id: str) -> WorkflowExecution | None:
        client = await self._get_client()
        try:
            execution = await client.workflows.executions.get_workflow_execution_async(
                execution_id=execution_id
            )
        except Exception as error:
            status = getattr(error, "status_code", getattr(error, "status", None))
            code = str(getattr(error, "code", "")).casefold()
            if status == 404 or "not_found" in code or "not found" in code:
                return None
            raise WorkflowExecutionLookupError(
                "workflow execution lookup failed"
            ) from None
        return _map_execution(execution)

    async def start_execution(
        self,
        *,
        workflow_identifier: str,
        input: dict[str, Any],
        execution_id: str,
    ) -> WorkflowExecution:
        client = await self._get_client()
        execution = await client.workflows.execute_workflow_async(
            workflow_identifier=workflow_identifier,
            input=input,
            execution_id=execution_id,
        )
        return _map_execution(execution)


class WrapupReconciler:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        executions: WorkflowExecutionGateway,
        genesys: GenesysGateway,
        now: Callable[[], datetime],
        lease_duration: timedelta = timedelta(seconds=30),
        max_attempts: int = 3,
        notifications: NotificationDispatcher | None = None,
    ) -> None:
        self._sessions = sessions
        self._executions = executions
        self._genesys = genesys
        self._now = now
        self._lease_duration = lease_duration
        self._max_attempts = max_attempts
        self._notifications = notifications

    def _outbox(self, session: AsyncSession) -> WrapupOutboxRepository:
        return WrapupOutboxRepository(
            session,
            lease_duration=self._lease_duration,
            max_attempts=self._max_attempts,
            clock=self._now,
        )

    async def reconcile_once(self) -> ReconcileResult:
        async with self._sessions() as session:
            claim = await self._outbox(session).claim_next(self._now())
        if claim is None:
            return ReconcileResult(state="empty")

        result = claim.result
        try:
            execution = await self._executions.get_execution(claim.execution_id)
            if execution is None:
                execution = await self._executions.start_execution(
                    workflow_identifier=WRAPUP_WORKFLOW_NAME,
                    input=WrapupInput(call_id=claim.call_id).model_dump(mode="json"),
                    execution_id=claim.execution_id,
                )
            async with self._sessions() as session:
                await self._outbox(session).mark_started(claim, claim.execution_id)
        except Exception:
            return await self._retry_or_fail(claim, result)

        status = _execution_status(execution.status)
        if status in _RUNNING_STATES:
            return ReconcileResult(
                state="running",
                call_id=claim.call_id,
                execution_id=claim.execution_id,
            )
        if status != "COMPLETED":
            if execution.result is not None:
                try:
                    result = self._decode_result(execution.result, claim.call_id)
                except ValueError:
                    result = claim.result
            return await self._permanent_failure(claim, result)

        try:
            if execution.result is None:
                raise ValueError("workflow result is missing")
            result = self._decode_result(execution.result, claim.call_id)
            result = await self._persist_result(claim, result)
            notification = await self._deliver_genesys(claim, result)
            # Task 10 boundary: notifications dispatch after Genesys delivery and before
            # outbox completion, through the same idempotent service the workflow uses.
            await self._dispatch_notifications(result)
            async with self._sessions() as session:
                calls = CallRepository(session)
                persisted = await calls.get_wrapup_result(claim.call_id)
                current_notification = await calls.get_genesys_notification(claim.call_id)
                if persisted is None or current_notification is None:
                    raise RuntimeError("wrap-up result or delivery is missing")
                if current_notification.delivery_state not in _DELIVERED_STATES:
                    raise RuntimeError("wrap-up delivery is not complete")
                await self._require_notifications_settled(session, claim.call_id, result)
                await self._outbox(session).save_result(claim, persisted)
                await self._outbox(session).complete(claim)
            return ReconcileResult(
                state="completed",
                call_id=claim.call_id,
                execution_id=claim.execution_id,
                disposition=result.disposition,
                provider_reference=notification.provider_reference,
            )
        except Exception:
            return await self._retry_or_fail(claim, result)

    def _decode_result(self, payload: dict[str, Any], call_id: UUID) -> WrapupResult:
        nested = payload.get("result")
        if "call_id" not in payload and isinstance(nested, dict):
            payload = nested
        try:
            result = WrapupResult.model_validate(payload)
        except ValueError:
            raise ValueError("workflow result is invalid") from None
        if result.call_id != call_id:
            raise ValueError("workflow result does not match the outbox claim")
        return result

    async def _persist_result(
        self, claim: WrapupOutboxClaim, result: WrapupResult
    ) -> WrapupResult:
        async with self._sessions() as session:
            stored = await CallRepository(session).complete_wrapup(
                claim.call_id, result, result.consent_evidence
            )
            await self._outbox(session).save_result(claim, stored)
            return stored

    async def _deliver_genesys(
        self, claim: WrapupOutboxClaim, result: WrapupResult
    ) -> NotificationRecord:
        async with self._sessions() as session:
            calls = CallRepository(session)
            call = await calls.get(claim.call_id)
            notification = await calls.get_genesys_notification(claim.call_id)
        if call is None or notification is None:
            raise RuntimeError("call or Genesys notification is missing")
        if notification.delivery_state in _DELIVERED_STATES:
            return notification

        key = notification.idempotency_key
        current = await self._genesys.get_disposition(call.genesys_conversation_id)
        if current is not None:
            # A pre-existing value without our exact key and disposition is not proof of delivery.
            if (
                current.correlation_key != key
                or current.disposition != result.disposition
            ):
                raise RuntimeError("Genesys disposition state is uncertain")
            delivery = DeliveryResult(
                channel="genesys_disposition",
                idempotency_key=key,
                state="sent",
                provider_reference=(
                    current.provider_reference or notification.provider_reference
                ),
            )
        else:
            async with self._sessions() as session:
                await CallRepository(session).record_notification_attempt(
                    claim.call_id, key
                )
            delivery = await self._genesys.send_disposition(
                GenesysDisposition(
                    conversation_id=call.genesys_conversation_id,
                    disposition=result.disposition,
                    correlation_key=key,
                    note=result.reason,
                ),
                key,
            )
        async with self._sessions() as session:
            return await CallRepository(session).complete_notification(
                claim.call_id, key, delivery
            )

    async def _dispatch_notifications(self, result: WrapupResult) -> None:
        """Dispatch the Task 10 boundary; fail closed when a dispatch exists but is unwired.

        Review outcomes carry no dispatch and skip this. A dispatch with no configured
        dispatcher raises into the bounded retry/failed-review rules rather than completing
        silently without notifications.
        """

        dispatch = result.notification_dispatch
        if dispatch is None:
            return
        dispatcher = self._notifications or get_configured_notification_dispatcher()
        if dispatcher is None:
            raise RuntimeError("notification dispatch is not configured")
        await dispatcher.dispatch(dispatch)

    async def _require_notifications_settled(
        self, session: AsyncSession, call_id: UUID, result: WrapupResult
    ) -> None:
        """Outbox completion requires every notified channel in a terminal recorded state.

        A pending (read-back-review) channel raises into the bounded retry rules; the
        notification service's own idempotency and read-back reconciliation guarantee the
        retry never blindly resends. Terminal states — delivered, skipped, failed — persist.
        """

        if result.notification_dispatch is None:
            return
        store = NotificationRepository(session)
        for channel in NOTIFICATION_CHANNELS:
            record = await store.get_by_key(call_id, notification_key(call_id, channel))
            if record is None or record.delivery_state not in TERMINAL_DELIVERY_STATES:
                raise RuntimeError("call notifications are not settled")

    async def _retry_or_fail(
        self, claim: WrapupOutboxClaim, result: WrapupResult | None
    ) -> ReconcileResult:
        if claim.attempts < self._max_attempts:
            try:
                async with self._sessions() as session:
                    await self._outbox(session).release(claim, retryable=True)
            except StaleClaimError:
                pass
            return ReconcileResult(
                state="retrying",
                call_id=claim.call_id,
                execution_id=claim.execution_id,
            )
        return await self._permanent_failure(claim, result)

    async def _permanent_failure(
        self, claim: WrapupOutboxClaim, result: WrapupResult | None
    ) -> ReconcileResult:
        selected = result or claim.result
        if selected is None:
            async with self._sessions() as session:
                selected = await CallRepository(session).get_wrapup_result(claim.call_id)
        if selected is None:
            selected = WrapupResult(
                call_id=claim.call_id,
                disposition="review_required",
                ticket_action="review",
                review_required=True,
                reason=_FAILURE_REASON,
            )
        try:
            selected = await self._persist_result(claim, selected)
            async with self._sessions() as session:
                await self._outbox(session).release(claim, retryable=False)
        except StaleClaimError:
            pass
        return ReconcileResult(
            state="failed",
            call_id=claim.call_id,
            execution_id=claim.execution_id,
            disposition="review_required",
        )


_reconciler_factory: Callable[[], WrapupReconciler] | None = None


def configure_reconciler(factory: Callable[[], WrapupReconciler] | None) -> None:
    global _reconciler_factory
    _reconciler_factory = factory


def get_configured_reconciler() -> WrapupReconciler:
    if _reconciler_factory is None:
        raise ReconcilerConfigurationError("wrap-up reconciler is not configured")
    return _reconciler_factory()
