"""`GET /auth/uaepass/callback`: the UAEPASS OIDC redirect target (plan task 5).

The mocked boundary delivers the full callback context as query parameters — the authorization code
and state from the redirect, the ID-token nonce, the PKCE verifier and the redirect URI — and the
shared OIDC state store validates every value against the persisted row before atomically consuming
it. Authentication completes only after the code exchange with the stored verifier, and the
verified identity is persisted against the backend call. Failures answer value-free: an invalid,
expired or replayed callback gets 401, a provider failure 502, and no caller context leaks.
"""

from typing import Annotated

from dda_call_center.adapters.base import GatewayError, UaePassGateway
from dda_call_center.db import get_session
from dda_call_center.models import VerifiedIdentity
from dda_call_center.security import OIDCCallback, OIDCError
from dda_call_center.services.authentication import (
    AuthenticationService,
    AuthStorageError,
)
from env.dda_call_center import Settings
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


def _settings(request: Request) -> Settings:
    return request.app.state.settings


@router.get(
    "/uaepass/callback",
    operation_id="dda_uaepass_callback",
    summary="Validate the OIDC callback, exchange the code, and store the verified identity",
)
async def uaepass_callback(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    code: Annotated[str, Query(min_length=1)],
    state: Annotated[str, Query(min_length=1)],
    nonce: Annotated[str, Query(min_length=1)],
    code_verifier: Annotated[str, Query(min_length=43, max_length=128)],
    redirect_uri: Annotated[str, Query(min_length=1)],
) -> VerifiedIdentity:
    try:
        callback = OIDCCallback.model_validate(
            {
                "code": code,
                "state": state,
                "nonce": nonce,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
            }
        )
    except ValidationError:
        raise HTTPException(status_code=400, detail="Malformed OIDC callback") from None

    uaepass = getattr(request.app.state, "uaepass_gateway", None)
    if not isinstance(uaepass, UaePassGateway):
        raise HTTPException(
            status_code=503, detail="UAEPASS authentication is not configured"
        )
    service = AuthenticationService(
        session, settings=_settings(request), uaepass=uaepass
    )
    try:
        return await service.complete_uaepass(callback)
    except OIDCError:
        raise HTTPException(
            status_code=401, detail="OIDC callback validation failed"
        ) from None
    except GatewayError:
        raise HTTPException(
            status_code=502, detail="Authentication provider request failed"
        ) from None
    except AuthStorageError:
        raise HTTPException(status_code=500, detail="Identity storage failed") from None
