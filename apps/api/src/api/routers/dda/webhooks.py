"""`POST /webhooks/genesys`: signed Genesys call-event intake (plan task 5).

The route verifies the raw-body HMAC before anything else, records a value-free security event on
rejection, creates (or returns) the backend call, and texts the single-use UAEPASS link to the
event's ANI. The ANI only addresses the SMS: on its own it never authenticates the caller. The SMS
gateway and the UAEPASS gateway are read from `app.state` so tests inject the Task 4 mocks; a
missing gateway answers 503 rather than reaching a real external system.
"""

import hashlib
from typing import Annotated

from dda_call_center.adapters.base import (
    GatewayError,
    NotificationGateway,
    UaePassGateway,
)
from dda_call_center.adapters.genesys import (
    GENESYS_SIGNATURE_HEADER,
    GenesysAdapter,
    GenesysConfigurationError,
)
from dda_call_center.db import get_session
from dda_call_center.models import CallRecord, SmsMessage, WebhookEventCreate
from dda_call_center.repositories import CallRepository
from dda_call_center.services.authentication import (
    AuthConfigurationError,
    AuthenticationService,
)
from dda_call_center.services.calls import CallService
from env.dda_call_center import Settings
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _uaepass_gateway(request: Request) -> UaePassGateway:
    gateway = getattr(request.app.state, "uaepass_gateway", None)
    if not isinstance(gateway, UaePassGateway):
        raise HTTPException(
            status_code=503, detail="UAEPASS authentication is not configured"
        )
    return gateway


def _notification_gateway(request: Request) -> NotificationGateway:
    gateway = getattr(request.app.state, "notification_gateway", None)
    if not isinstance(gateway, NotificationGateway):
        raise HTTPException(status_code=503, detail="SMS delivery is not configured")
    return gateway


async def _record_rejected_signature(session: AsyncSession, raw_body: bytes) -> None:
    """Best-effort security event: the 401 stands even when the recording itself fails."""

    digest = hashlib.sha256(raw_body).hexdigest()
    try:
        await CallRepository(session).record_webhook(
            WebhookEventCreate(
                provider="genesys",
                event="invalid_signature",
                event_id=f"sha256:{digest}",
                payload_hash=digest,
                processing_state="rejected",
            )
        )
    except SQLAlchemyError:
        await session.rollback()


@router.post(
    "/genesys",
    operation_id="dda_genesys_webhook",
    summary="Verify a signed Genesys call event, start the call, and text the auth link",
)
async def genesys_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CallRecord:
    raw_body = await request.body()
    settings = _settings(request)
    try:
        adapter = GenesysAdapter.from_settings(settings)
    except GenesysConfigurationError:
        raise HTTPException(
            status_code=503, detail="Genesys intake is not configured"
        ) from None

    if not adapter.verify_signature(
        raw_body, request.headers.get(GENESYS_SIGNATURE_HEADER, "")
    ):
        await _record_rejected_signature(session, raw_body)
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    try:
        event = adapter.parse_call_event(raw_body)
    except ValueError:
        raise HTTPException(
            status_code=400, detail="Malformed Genesys call event"
        ) from None

    call = await CallService(session).start_call(event)
    try:
        link = await AuthenticationService(
            session, settings=settings, uaepass=_uaepass_gateway(request)
        ).begin_uaepass(call.id)
    except AuthConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None

    try:
        await _notification_gateway(request).send_sms(
            SmsMessage(
                to=event.ani,
                body=f"Your single-use DDA sign-in link: {link.url}",
                language=event.language,
            ),
            idempotency_key=f"uaepass-auth-link-{call.id}",
        )
    except GatewayError:
        raise HTTPException(status_code=502, detail="SMS delivery failed") from None
    return call
