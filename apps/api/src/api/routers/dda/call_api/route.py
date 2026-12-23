"""The allowlisted DDA Call API, mounted at ``/call-api`` by the scaffold file router.

``get_call_context`` exchanges a single-use token. Every other operation requires the returned
``call_session_id`` as a bearer credential and revalidates current backend session, call, identity,
and action state. There is deliberately no close-ticket route.
"""

import hashlib
from typing import Annotated, NoReturn
from uuid import uuid4

from db.models.dda_call_center import TicketAction
from dda_call_center.adapters.base import GatewayError, ServiceNowGateway
from dda_call_center.db import get_session
from dda_call_center.models import Ticket, TicketCreate, TicketUpdate
from dda_call_center.services.context import (
    ActionNotAllowedError,
    CallAction,
    CallContext,
    CallContextService,
    CallStateError,
    ContextConfigurationError,
    ContextError,
    ContextStorageError,
    ContextTokenError,
    SessionExpiredError,
    TicketAccessDeniedError,
    UnauthenticatedCallError,
    UnverifiedIdentityError,
)
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .schemas import (
    CallStateResponse,
    ClosureResponseInput,
    ClosureResponseRecord,
    ContextExchangeInput,
    CreateTicketInput,
    EscalateTicketInput,
    UpdateTicketInput,
)

router = APIRouter(tags=["call-api"])
_bearer = HTTPBearer(auto_error=False)


async def call_session_id(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Security(_bearer)
    ],
) -> str:
    """Return only the presented bearer credential; authorization happens in the service."""

    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials
    ):
        raise HTTPException(
            status_code=401,
            detail="call session authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials.credentials


def _optional_servicenow(request: Request) -> ServiceNowGateway | None:
    gateway = getattr(request.app.state, "servicenow_gateway", None)
    return gateway if isinstance(gateway, ServiceNowGateway) else None


def _servicenow(request: Request) -> ServiceNowGateway:
    gateway = _optional_servicenow(request)
    if gateway is None:
        raise HTTPException(status_code=503, detail="ServiceNow is not configured")
    return gateway


def _raise_context_error(error: ContextError) -> NoReturn:
    """Map failures to value-free responses that reveal no identity, ticket, or token data."""

    if isinstance(error, UnauthenticatedCallError):
        raise HTTPException(
            status_code=401,
            detail="call session authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    if isinstance(error, ContextConfigurationError):
        raise HTTPException(
            status_code=503, detail="ServiceNow is not configured"
        ) from None
    if isinstance(error, ContextStorageError):
        raise HTTPException(
            status_code=500, detail="call context storage failed"
        ) from None
    if isinstance(
        error,
        ContextTokenError
        | SessionExpiredError
        | CallStateError
        | UnverifiedIdentityError
        | ActionNotAllowedError
        | TicketAccessDeniedError,
    ):
        raise HTTPException(
            status_code=403, detail="call context request is not authorized"
        ) from None
    raise HTTPException(
        status_code=403, detail="call context request is not authorized"
    ) from None


def _raise_gateway_error(error: GatewayError) -> NoReturn:
    raise HTTPException(status_code=502, detail="ServiceNow request failed") from None


@router.post(
    "/get_call_context",
    operation_id="get_call_context",
    summary="Exchange a single-use token for minimum authorized call context",
    description="Consumes the context token exactly once and returns a short-lived call session.",
)
async def get_call_context(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    payload: ContextExchangeInput,
) -> CallContext:
    try:
        return await CallContextService(
            session, _servicenow(request)
        ).exchange_context(payload.token)
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)


@router.get(
    "/list_caller_tickets",
    operation_id="list_caller_tickets",
    summary="List tickets scoped to the verified caller",
    description="Revalidates the call session and uses only the backend-verified identity.",
)
async def list_caller_tickets(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
) -> list[Ticket]:
    gateway = _servicenow(request)
    try:
        authorized = await CallContextService(
            session, gateway
        ).require_authorized_call(session_id, CallAction.LIST_CALLER_TICKETS)
        return await gateway.list_tickets(authorized.identity.subject)
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)


@router.get(
    "/get_ticket_details/{ticket_id}",
    operation_id="get_ticket_details",
    summary="Get details for a ticket owned by the verified caller",
    description="Checks verified-subject ticket scope before fetching ticket details.",
)
async def get_ticket_details(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
    ticket_id: Annotated[str, Path(min_length=1, max_length=255)],
) -> Ticket:
    gateway = _servicenow(request)
    service = CallContextService(session, gateway)
    try:
        authorized = await service.require_authorized_call(
            session_id, CallAction.GET_TICKET_DETAILS
        )
        await service.require_owned_ticket(authorized.identity, ticket_id)
        return await gateway.get_ticket(ticket_id)
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)


@router.post(
    "/create_ticket",
    operation_id="create_ticket",
    summary="Create a ticket for the verified caller",
    description="Derives caller identity from the backend; caller-supplied identity is forbidden.",
)
async def create_ticket(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
    payload: CreateTicketInput,
) -> Ticket:
    gateway = _servicenow(request)
    try:
        authorized = await CallContextService(
            session, gateway
        ).require_authorized_call(session_id, CallAction.CREATE_TICKET)
        return await gateway.create_ticket(
            TicketCreate(
                caller_subject=authorized.identity.subject,
                subject=payload.subject,
                description=payload.description,
            )
        )
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)


@router.patch(
    "/update_ticket/{ticket_id}",
    operation_id="update_ticket",
    summary="Update an owned ticket without changing its state",
    description="Checks ticket ownership and excludes state changes, including ticket closure.",
)
async def update_ticket(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
    ticket_id: Annotated[str, Path(min_length=1, max_length=255)],
    payload: UpdateTicketInput,
) -> Ticket:
    gateway = _servicenow(request)
    service = CallContextService(session, gateway)
    try:
        authorized = await service.require_authorized_call(
            session_id, CallAction.UPDATE_TICKET
        )
        await service.require_owned_ticket(authorized.identity, ticket_id)
        return await gateway.update_ticket(
            ticket_id,
            TicketUpdate(
                subject=payload.subject,
                description=payload.description,
                work_notes=payload.work_notes,
            ),
        )
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)


@router.post(
    "/escalate_ticket/{ticket_id}",
    operation_id="escalate_ticket",
    summary="Escalate an owned ticket for human handling",
    description="Revalidates session scope and verified-subject ticket ownership before escalation.",
)
async def escalate_ticket(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
    ticket_id: Annotated[str, Path(min_length=1, max_length=255)],
    payload: EscalateTicketInput,
) -> Ticket:
    gateway = _servicenow(request)
    service = CallContextService(session, gateway)
    try:
        authorized = await service.require_authorized_call(
            session_id, CallAction.ESCALATE_TICKET
        )
        await service.require_owned_ticket(authorized.identity, ticket_id)
        return await gateway.escalate_ticket(ticket_id, payload.reason)
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)


@router.post(
    "/record_closure_response/{ticket_id}",
    operation_id="record_closure_response",
    summary="Record the caller's exact closure response without closing the ticket",
    description="Stores untrusted question and answer text as data; post-call consent verification remains separate.",
)
async def record_closure_response(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
    ticket_id: Annotated[str, Path(min_length=1, max_length=255)],
    payload: ClosureResponseInput,
) -> ClosureResponseRecord:
    gateway = _servicenow(request)
    service = CallContextService(session, gateway)
    try:
        authorized = await service.require_authorized_call(
            session_id, CallAction.RECORD_CLOSURE_RESPONSE
        )
        await service.require_owned_ticket(authorized.identity, ticket_id)
        digest = hashlib.sha256(ticket_id.encode("utf-8")).hexdigest()
        await session.execute(
            insert(TicketAction)
            .values(
                id=uuid4(),
                call_id=authorized.call.id,
                ticket_id=ticket_id,
                action_type=CallAction.RECORD_CLOSURE_RESPONSE.value,
                reason=payload.answer,
                result={
                    "question": payload.question,
                    "response_recorded": True,
                },
                idempotency_key=(
                    f"closure-response-{authorized.call.id}-{digest}"
                ),
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
        await session.commit()
        return ClosureResponseRecord(
            ticket_id=ticket_id, response_recorded=True
        )
    except ContextError as error:
        _raise_context_error(error)
    except GatewayError as error:
        _raise_gateway_error(error)
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            status_code=500, detail="call context storage failed"
        ) from None


@router.post(
    "/transfer_call",
    operation_id="transfer_call",
    summary="Transition an authorized active call to transferred",
    description="Requires the transfer_call scope and an active backend call state.",
)
async def transfer_call(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
) -> CallStateResponse:
    try:
        await CallContextService(
            session, _optional_servicenow(request)
        ).transition_call(session_id, CallAction.TRANSFER_CALL, "transferred")
        return CallStateResponse(state="transferred")
    except ContextError as error:
        _raise_context_error(error)


@router.post(
    "/hang_up",
    operation_id="hang_up",
    summary="Transition an authorized active call to ended",
    description="Requires the hang_up scope and an active backend call state.",
)
async def hang_up(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_id: Annotated[str, Depends(call_session_id)],
) -> CallStateResponse:
    try:
        await CallContextService(
            session, _optional_servicenow(request)
        ).transition_call(session_id, CallAction.HANG_UP, "ended")
        return CallStateResponse(state="ended")
    except ContextError as error:
        _raise_context_error(error)
