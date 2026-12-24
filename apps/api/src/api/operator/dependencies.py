"""Operator session dependencies: ``require_operator`` and ``require_operator_csrf``.

``require_operator`` authenticates the ``dda_operator_session`` cookie against the hashed
server-side record — expiry, revocation, and role are all re-checked on every call — and
answers value-free 401/403s. ``require_operator_csrf`` layers the mutation check on top: the
``x-operator-csrf`` header must match the session's stored CSRF secret, compared in constant
time by the service. The readable ``dda_operator_csrf`` cookie exists so the browser can
copy its value into that header; the cookie alone never authenticates a mutation.
"""

from typing import Annotated

from dda_call_center.db import get_session
from dda_call_center.operator.session import (
    OperatorAuthenticationError,
    OperatorAuthorizationError,
    OperatorPrincipal,
    OperatorSessionError,
    OperatorSessionService,
)
from env.dda_call_center import Settings
from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

SESSION_COOKIE = "dda_operator_session"
CSRF_COOKIE = "dda_operator_csrf"
CSRF_HEADER = "x-operator-csrf"


def operator_settings(request: Request) -> Settings:
    """Return operator demo settings or explicitly injected DDA settings, failing closed."""

    settings = getattr(request.app.state, "operator_settings", None)
    if not isinstance(settings, Settings):
        settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise HTTPException(
            status_code=503, detail="operator sign-in is not configured"
        )
    return settings


def _service(request: Request, session: AsyncSession) -> OperatorSessionService:
    return OperatorSessionService(session, operator_settings(request))


async def require_operator(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> OperatorPrincipal:
    """Authenticate the session cookie; every failure is value-free and fails closed."""

    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(
            status_code=401, detail="operator session authentication required"
        )
    try:
        return await _service(request, session).authenticate(token)
    except OperatorAuthenticationError:
        raise HTTPException(
            status_code=401, detail="operator session authentication required"
        ) from None
    except OperatorAuthorizationError:
        raise HTTPException(
            status_code=403, detail="operator role is not authorized"
        ) from None
    except OperatorSessionError:
        raise HTTPException(
            status_code=500, detail="operator session validation failed"
        ) from None


async def require_operator_csrf(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[OperatorPrincipal, Depends(require_operator)],
) -> OperatorPrincipal:
    """Require the CSRF header to match the session's stored secret on mutations."""

    csrf_token = request.headers.get(CSRF_HEADER)
    if not csrf_token:
        raise HTTPException(status_code=403, detail="operator CSRF token required")
    try:
        valid = await _service(request, session).validate_csrf(principal, csrf_token)
    except OperatorSessionError:
        raise HTTPException(
            status_code=500, detail="operator session validation failed"
        ) from None
    if not valid:
        raise HTTPException(status_code=403, detail="operator CSRF validation failed")
    return principal
