"""Secured operator call queue, detail, and audited contact-reveal routes.

The parent ``secured`` package supplies ``require_operator`` to every operation. Contact reveal
additionally requires ``require_operator_csrf`` and returns full synthetic contact fields only
after its append-only audit event commits. Initial queue/detail responses use explicit DTOs that
exclude identity subjects, contact fields, voice-session material, tokens, and provider data.
"""

from typing import Annotated
from uuid import UUID

from dda_call_center.adapters.base import ServiceNowGateway
from dda_call_center.db import get_session
from dda_call_center.operator.read_models import (
    CallDetail,
    CallQueueFilter,
    CallQueueItem,
    ContactDetails,
    OperatorCallNotFound,
    OperatorReadService,
    ReviewFilter,
)
from dda_call_center.operator.repository import OperatorRepositoryError
from dda_call_center.operator.session import OperatorPrincipal
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.operator.dependencies import require_operator_csrf

router = APIRouter(tags=["operator"])


def _servicenow(request: Request) -> ServiceNowGateway:
    gateway = getattr(request.app.state, "operator_servicenow_gateway", None)
    if not isinstance(gateway, ServiceNowGateway):
        gateway = getattr(request.app.state, "servicenow_gateway", None)
    if not isinstance(gateway, ServiceNowGateway):
        raise HTTPException(status_code=503, detail="ServiceNow is not configured")
    return gateway


def _service(request: Request, session: AsyncSession) -> OperatorReadService:
    return OperatorReadService(session, _servicenow(request))


@router.get(
    "",
    operation_id="list_operator_calls",
    summary="List the bounded post-call operator queue",
    description=(
        "Returns at most 50 calls that have a WrapupOutbox row, newest first. Filters by "
        "`review`, language, and disposition. Review state is `required` for incomplete "
        "wrap-up, non-completed ticket intents, failed or pending delivery, or a ServiceNow "
        "projection failure; otherwise it is `open`. Ticket projections use at most five "
        "concurrent gateway reads. Initial rows never contain full contact details, identity "
        "subjects, call-session IDs, OIDC/PKCE or context tokens, webhook secrets, or provider "
        "credentials."
    ),
)
async def list_operator_calls(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    review: Annotated[ReviewFilter, Query()] = "all",
    language: Annotated[
        str | None, Query(min_length=1, max_length=16)
    ] = None,
    disposition: Annotated[
        str | None, Query(min_length=1, max_length=64)
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
) -> list[CallQueueItem]:
    try:
        return await _service(request, session).list_calls(
            CallQueueFilter(
                review_state=review,
                language=language,
                disposition=disposition,
                limit=limit,
            )
        )
    except OperatorRepositoryError:
        raise HTTPException(
            status_code=500, detail="operator call read failed"
        ) from None
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            status_code=500, detail="operator call read failed"
        ) from None


@router.get(
    "/{call_id}",
    operation_id="get_operator_call",
    summary="Read one post-call review detail",
    description=(
        "Returns the grounded summary, consent evidence, Postgres delivery and survey data, "
        "and ServiceNow ticket ID, subject, state, informational sentiment, and work notes. "
        "The call must have a WrapupOutbox row; a missing call answers a value-free 404. "
        "Projection failures mark the detail `required`. Full contact details and all voice, "
        "identity, token, webhook, and provider credential material are excluded."
    ),
)
async def get_operator_call(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    call_id: Annotated[UUID, Path()],
) -> CallDetail:
    try:
        return await _service(request, session).get_call(call_id)
    except OperatorCallNotFound:
        raise HTTPException(
            status_code=404, detail="operator call not found"
        ) from None
    except OperatorRepositoryError:
        raise HTTPException(
            status_code=500, detail="operator call read failed"
        ) from None
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            status_code=500, detail="operator call read failed"
        ) from None


@router.post(
    "/{call_id}/contact-reveal",
    operation_id="reveal_operator_call_contact",
    summary="Reveal full synthetic contact details with an audit event",
    description=(
        "Requires the secured operator session and the `x-operator-csrf` header. Appends a "
        "`contact_reveal` audit event before returning full name, email, and phone number. "
        "The audit contains the operator and call IDs but no revealed values, identity "
        "subject, raw tokens, or provider response bodies. Initial queue and detail payloads "
        "remain contact-free."
    ),
)
async def reveal_operator_call_contact(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    call_id: Annotated[UUID, Path()],
    principal: Annotated[OperatorPrincipal, Depends(require_operator_csrf)],
) -> ContactDetails:
    try:
        return await _service(request, session).reveal_contact(call_id, principal)
    except OperatorCallNotFound:
        raise HTTPException(
            status_code=404, detail="operator call not found"
        ) from None
    except OperatorRepositoryError:
        raise HTTPException(
            status_code=500, detail="operator contact reveal failed"
        ) from None
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            status_code=500, detail="operator contact reveal failed"
        ) from None
