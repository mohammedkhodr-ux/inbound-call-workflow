"""`GET /auth/uaepass/callback`: the UAEPASS OIDC redirect target (plan task 5, hardened).

The browser callback accepts ONLY `code` and `state`; any other query parameter — including a
browser-supplied PKCE verifier, nonce, or redirect URI — is rejected with 400. The shared store
atomically claims the stored row, the code is exchanged server-side with the stored verifier and
registered redirect URI, the ID token is validated (signature, issuer, audience, expiry, stored
nonce) through the gateway, and consumption plus identity storage finalize in one transaction.
Provider or validation failure releases the claim so the callback stays retryable. Failures answer
value-free and never reveal caller context.
"""

from typing import Annotated

from dda_call_center.adapters.base import GatewayError, UaePassGateway
from dda_call_center.db import get_session
from dda_call_center.models import VerifiedIdentity
from dda_call_center.security import OIDCCallback, OIDCError
from dda_call_center.services.authentication import (
    AuthConfigurationError,
    AuthenticationService,
    AuthStorageError,
    IdentityAlreadyVerifiedError,
)
from dda_call_center.services.oidc_state_store import OIDCStateStoreError
from env.dda_call_center import Settings
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()

_CALLBACK_PARAMETERS = frozenset({"code", "state"})


def _settings(request: Request) -> Settings:
    return request.app.state.settings


@router.get(
    "/uaepass/callback",
    operation_id="dda_uaepass_callback",
    summary="Claim the stored state, exchange the code, validate the ID token, and finalize",
    description=(
        "The UAEPASS OIDC redirect target. Accepts ONLY the `code` and `state` query "
        "parameters; any other parameter is rejected with 400. The backend atomically claims "
        "the stored state, exchanges the code server-side with the stored PKCE verifier and "
        "registered redirect URI, validates the ID token (signature, issuer, audience, expiry, "
        "stored nonce), and finalizes consumption plus identity storage in one transaction. "
        "Provider or validation failure releases the claim so the callback stays retryable; "
        "failures answer value-free and never reveal caller context."
    ),
)
async def uaepass_callback(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    code: Annotated[str, Query(min_length=1)],
    state: Annotated[str, Query(min_length=1)],
) -> VerifiedIdentity:
    extra = set(request.query_params) - _CALLBACK_PARAMETERS
    if extra:
        # Browser-supplied verifier, nonce, or redirect-uri inputs are invalid, not ignored.
        raise HTTPException(status_code=400, detail="unsupported callback parameters")

    uaepass = getattr(request.app.state, "uaepass_gateway", None)
    if not isinstance(uaepass, UaePassGateway):
        raise HTTPException(
            status_code=503, detail="UAEPASS authentication is not configured"
        )
    service = AuthenticationService(
        session, settings=_settings(request), uaepass=uaepass
    )
    try:
        return await service.complete_uaepass(OIDCCallback(code=code, state=state))
    except OIDCError:
        raise HTTPException(
            status_code=401, detail="OIDC callback validation failed"
        ) from None
    except IdentityAlreadyVerifiedError:
        raise HTTPException(
            status_code=409, detail="the call already has a verified identity"
        ) from None
    except AuthConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None
    except GatewayError:
        raise HTTPException(
            status_code=502, detail="Authentication provider request failed"
        ) from None
    except (AuthStorageError, OIDCStateStoreError):
        raise HTTPException(
            status_code=500, detail="authentication storage failed"
        ) from None
