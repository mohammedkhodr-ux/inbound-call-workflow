"""`POST /webhooks/genesys`: signed Genesys call-event intake (plan task 5, hardened).

The route verifies the raw-body HMAC before anything else and records a value-free security event
on rejection. It then creates or returns the backend call and atomically records the provider/event
DEDUPLICATION record BEFORE any authentication or SMS side effect: sequential and concurrent
retries of the same signed event are acknowledged without creating additional OIDC states or SMS
deliveries. The ANI only addresses the SMS: on its own it never authenticates the caller. The SMS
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
from dda_call_center.adapters.mistral import (
    MISTRAL_SIGNATURE_HEADER,
    MistralConfigurationError,
)
from dda_call_center.db import get_session
from dda_call_center.models import (
    AcceptedWebhook,
    CallRecord,
    SmsMessage,
    WebhookEventCreate,
)
from dda_call_center.repositories import CallRepository
from dda_call_center.services.authentication import (
    AuthConfigurationError,
    AuthenticationService,
    AuthStorageError,
    IdentityAlreadyVerifiedError,
)
from dda_call_center.services.calls import CallService
from dda_call_center.services.oidc_state_store import (
    OIDCStateExistsError,
    OIDCStateStoreError,
)
from dda_call_center.services.wrapup import (
    InvalidMistralSignature,
    MalformedMistralWebhook,
    handle_mistral_webhook,
)
from dda_call_center.templates.sms import render_authentication_body
from env.dda_call_center import Settings
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()

_GENESYS_PROVIDER = "genesys"
_CALL_INBOUND_EVENT = "call_inbound"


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
                provider=_GENESYS_PROVIDER,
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
    summary="Verify a signed Genesys call event, deduplicate it, and start the call",
    description=(
        "Genesys signed call-event intake. Verifies the raw-body HMAC before anything else "
        "(401 on failure, with a value-free security event recorded), then creates or returns "
        "the backend call and atomically records the provider/event dedup record BEFORE any "
        "authentication or SMS side effect, so sequential and concurrent retries repeat "
        "nothing. On first delivery it starts the single-use UAEPASS authentication flow and "
        "sends the sign-in link by SMS to the ANI; the ANI only addresses the SMS and never "
        "authenticates the caller."
    ),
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

    # The call get-or-create and dedup insertion commit together BEFORE any authentication or SMS
    # side effect. The dedup insert wins exactly once per provider/event, so retries repeat nothing.
    call, first_delivery = await CallService(session).start_call_with_webhook(
        event,
        WebhookEventCreate(
            provider=_GENESYS_PROVIDER,
            event=_CALL_INBOUND_EVENT,
            event_id=event.conversation_id,
            payload_hash=hashlib.sha256(raw_body).hexdigest(),
        ),
    )
    if not first_delivery:
        # Duplicate delivery: acknowledge without repeating side effects.
        return call

    try:
        link = await AuthenticationService(
            session, settings=settings, uaepass=_uaepass_gateway(request)
        ).begin_uaepass(call.id)
    except IdentityAlreadyVerifiedError:
        raise HTTPException(
            status_code=409, detail="the call already has a verified identity"
        ) from None
    except OIDCStateExistsError:
        raise HTTPException(
            status_code=409, detail="an active authentication link already exists"
        ) from None
    except AuthConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None
    except (AuthStorageError, OIDCStateStoreError):
        raise HTTPException(
            status_code=500, detail="authentication storage failed"
        ) from None

    try:
        await _notification_gateway(request).send_sms(
            SmsMessage(
                to=event.ani,
                body=render_authentication_body(event.language, link.url),
                language=event.language,
            ),
            idempotency_key=f"uaepass-auth-link-{call.id}",
        )
    except GatewayError:
        raise HTTPException(status_code=502, detail="SMS delivery failed") from None
    return call


@router.post(
    "/mistral",
    operation_id="dda_mistral_webhook",
    summary="Verify a Mistral call event and atomically record durable wrap-up",
    status_code=202,
    description=(
        "Mistral voice-session event intake. Verifies the x-mistral-signature raw-body HMAC "
        "(401 on failure), acknowledges quickly with 202, and atomically writes the "
        "session_id + event dedup record together with its wrap-up outbox row for the "
        "internal reconciler; duplicate deliveries are acknowledged without repeating side "
        "effects. No workflow starts in the request path and no public listener exists."
    ),
)
async def mistral_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AcceptedWebhook:
    raw_body = await request.body()
    try:
        return await handle_mistral_webhook(
            raw_body,
            request.headers.get(MISTRAL_SIGNATURE_HEADER, ""),
            settings=_settings(request),
            session=session,
        )
    except InvalidMistralSignature:
        raise HTTPException(status_code=401, detail="Invalid webhook signature") from None
    except MalformedMistralWebhook:
        raise HTTPException(status_code=400, detail="Malformed Mistral webhook") from None
    except MistralConfigurationError:
        raise HTTPException(
            status_code=503, detail="Mistral webhook intake is not configured"
        ) from None
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(status_code=500, detail="Webhook storage failed") from None
