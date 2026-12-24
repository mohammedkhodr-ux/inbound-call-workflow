"""Secured, CSRF-protected operator work-note and escalation routes.

The parent ``secured`` package supplies session, expiry, revocation, and role checks. These two
mutations additionally require the operator CSRF header and a stable ``Idempotency-Key``. The
service commits pending intent/audit state before provider writes and reconciles retries by ticket
markers. No operator close-ticket route is defined here or elsewhere in the operator tree.
"""

from typing import Annotated, NoReturn
from uuid import UUID

from dda_call_center.adapters.base import ServiceNowGateway
from dda_call_center.db import get_session
from dda_call_center.models import DTO
from dda_call_center.operator.actions import (
    OperatorActionAuthorizationError,
    OperatorActionCallNotFound,
    OperatorActionError,
    OperatorActionKeyConflict,
    OperatorActionProviderError,
    OperatorActionValidationError,
    OperatorTicketService,
)
from dda_call_center.operator.models import OperatorActionResult
from dda_call_center.operator.repository import OperatorRepositoryError
from dda_call_center.operator.session import OperatorPrincipal
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request
from pydantic import BeforeValidator, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.operator.dependencies import require_operator_csrf

router = APIRouter(tags=["operator"])


def _strip_string(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


class WorkNoteInput(DTO):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: UUID
    note: Annotated[
        str, BeforeValidator(_strip_string), Field(min_length=1, max_length=4000)
    ]
    reason: Annotated[
        str, BeforeValidator(_strip_string), Field(min_length=1, max_length=500)
    ]


class EscalationInput(DTO):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: UUID
    reason: Annotated[
        str, BeforeValidator(_strip_string), Field(min_length=1, max_length=500)
    ]


IdempotencyKey = Annotated[
    str,
    BeforeValidator(_strip_string),
    Header(alias="Idempotency-Key", min_length=1, max_length=255),
]


def _servicenow(request: Request) -> ServiceNowGateway:
    gateway = getattr(request.app.state, "operator_servicenow_gateway", None)
    if not isinstance(gateway, ServiceNowGateway):
        gateway = getattr(request.app.state, "servicenow_gateway", None)
    if not isinstance(gateway, ServiceNowGateway):
        raise HTTPException(status_code=503, detail="ServiceNow is not configured")
    return gateway


def _raise_action_http(error: OperatorActionError) -> NoReturn:
    """Map every service failure to a fixed, value-free HTTP error."""

    if isinstance(error, OperatorActionValidationError):
        raise HTTPException(status_code=422, detail="operator action input is invalid") from None
    if isinstance(error, OperatorActionKeyConflict):
        raise HTTPException(status_code=409, detail="operator action key is already bound") from None
    if isinstance(error, OperatorActionAuthorizationError):
        raise HTTPException(status_code=403, detail="operator role is not authorized") from None
    if isinstance(error, OperatorActionCallNotFound):
        raise HTTPException(status_code=404, detail="operator call not found") from None
    if isinstance(error, OperatorActionProviderError):
        raise HTTPException(status_code=503, detail="operator ticket provider is unavailable") from None
    raise HTTPException(status_code=500, detail="operator ticket action failed") from None


@router.post(
    "/{ticket_id}/work-notes",
    operation_id="add_operator_ticket_work_note",
    summary="Add an audited idempotent ServiceNow work note",
    description=(
        "Requires the secured operator session, `x-operator-csrf`, and a 1–255 character "
        "`Idempotency-Key`. Strips and validates a 1–4000 character note and 1–500 character "
        "reason, then commits pending ticket intent and audit state before the provider write. "
        "The computed `operator:work-note:<header>` key and `[dda-operator:<key>]` marker make "
        "retries return the original result or reconcile an observed write without duplication; "
        "baseline work notes are preserved. Key reuse across calls, tickets, actions, or operators "
        "is rejected with a value-free error. This route never closes a ticket."
    ),
)
async def add_operator_ticket_work_note(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    ticket_id: Annotated[str, Path(min_length=1, max_length=255)],
    payload: WorkNoteInput,
    principal: Annotated[OperatorPrincipal, Depends(require_operator_csrf)],
    idempotency_key: IdempotencyKey,
) -> OperatorActionResult:
    try:
        return await OperatorTicketService(
            session, _servicenow(request)
        ).add_work_note(
            principal,
            payload.call_id,
            ticket_id,
            payload.note,
            payload.reason,
            idempotency_key,
        )
    except OperatorActionError as error:
        _raise_action_http(error)
    except OperatorRepositoryError:
        raise HTTPException(
            status_code=500, detail="operator ticket action storage failed"
        ) from None
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            status_code=500, detail="operator ticket action storage failed"
        ) from None


@router.post(
    "/{ticket_id}/escalations",
    operation_id="escalate_operator_ticket",
    summary="Escalate a ticket with an audited idempotent operator reason",
    description=(
        "Requires the secured operator session, `x-operator-csrf`, and a 1–255 character "
        "`Idempotency-Key`. Strips and validates a 1–500 character reason and commits pending "
        "ticket intent and audit state before escalation. The computed "
        "`operator:escalation:<header>` key and `[dda-operator:<key>]` marker preserve baseline "
        "notes and prevent blind or duplicate retries. Completed keys return their original "
        "result; uncertain or conflicting states remain failed/review with the original reason. "
        "This route only escalates and never closes a ticket."
    ),
)
async def escalate_operator_ticket(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    ticket_id: Annotated[str, Path(min_length=1, max_length=255)],
    payload: EscalationInput,
    principal: Annotated[OperatorPrincipal, Depends(require_operator_csrf)],
    idempotency_key: IdempotencyKey,
) -> OperatorActionResult:
    try:
        return await OperatorTicketService(
            session, _servicenow(request)
        ).escalate_ticket(
            principal,
            payload.call_id,
            ticket_id,
            payload.reason,
            idempotency_key,
        )
    except OperatorActionError as error:
        _raise_action_http(error)
    except OperatorRepositoryError:
        raise HTTPException(
            status_code=500, detail="operator ticket action storage failed"
        ) from None
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            status_code=500, detail="operator ticket action storage failed"
        ) from None
