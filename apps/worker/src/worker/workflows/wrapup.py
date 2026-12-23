"""Durable post-call wrap-up workflow (plan task 9).

All database, Mistral, model, and ServiceNow work stays inside the retryable activity. The
workflow input carries only the backend call ID and optional best-effort transcript. Task 10 will
consume the returned notification-dispatch boundary; no notification template or transport is
implemented here.
"""

from datetime import timedelta

import mistralai.workflows as workflows
from mistralai.workflows import Depends

with workflows.workflow.unsafe.imports_passed_through():
    from dda_call_center.models import WrapupInput, WrapupResult
    from dda_call_center.services.wrapup import (
        WRAPUP_WORKFLOW_NAME,
        WrapupService,
        run_wrapup,
    )


async def provide_wrapup_service() -> WrapupService | None:
    """Use the configured runtime, or allow tests/deployment wiring to inject a service."""

    return None


@workflows.activity(
    start_to_close_timeout=timedelta(seconds=30),
    retry_policy_max_attempts=3,
    retry_policy_backoff_coefficient=2.0,
)
async def run_wrapup_activity(
    params: WrapupInput,
    service: WrapupService | None = Depends(provide_wrapup_service),
) -> WrapupResult:
    return await run_wrapup(
        params.call_id,
        service=service,
        transcript=params.transcript,
    )


@workflows.workflow.define(name=WRAPUP_WORKFLOW_NAME)
class WrapupWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, params: WrapupInput) -> WrapupResult:
        return await run_wrapup_activity(params)
