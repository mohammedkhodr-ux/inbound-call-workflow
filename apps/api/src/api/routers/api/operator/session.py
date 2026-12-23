"""``POST``/``DELETE /api/operator/session``: synthetic demo sign-in and sign-out.

Sign-in requires a same-origin ``Origin`` header — a cross-site page cannot mint a session —
and issues a session only for the allowlisted ``synthetic-operator`` identity while the demo
is explicitly enabled. The raw session and CSRF tokens travel only in their cookies:
``dda_operator_session`` is HTTP-only, ``dda_operator_csrf`` is readable so the browser can
send it back as the ``x-operator-csrf`` header; both are ``SameSite=Lax``, ``Path=/``, carry
the configured max age, and are ``Secure`` only on HTTPS. Sign-out requires the authenticated
session plus the CSRF header, revokes the server-side record, and clears both cookies. Every
failure answers value-free.
"""

from typing import Annotated
from urllib.parse import SplitResult, urlsplit

from dda_call_center.db import get_session
from dda_call_center.operator.session import (
    OperatorAuthenticationError,
    OperatorPrincipal,
    OperatorSessionError,
    OperatorSessionService,
    OperatorSignInError,
)
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.operator.dependencies import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    operator_settings,
    require_operator_csrf,
)
from api.operator.schemas import OperatorSessionInput, OperatorSessionResponse

router = APIRouter(tags=["operator"])

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(parts: SplitResult) -> tuple[str, str, int] | None:
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return (scheme, parts.hostname.lower(), port or _DEFAULT_PORTS[scheme])


def _is_same_origin(request: Request) -> bool:
    """Whether the ``Origin`` header names exactly this request's own origin."""

    origin = request.headers.get("origin")
    if not origin:
        return False
    try:
        origin_key = _origin_key(urlsplit(origin))
        request_key = _origin_key(urlsplit(str(request.url)))
    except ValueError:
        return False
    return origin_key is not None and origin_key == request_key


# The module name contributes the `session` URL segment, so the empty path keeps both
# operations exactly at the mount point: /api/operator/session.
@router.post(
    "",
    operation_id="create_operator_session",
    summary="Sign in the synthetic demo operator",
    description=(
        "Creates a hashed server-side operator session for the allowlisted "
        "`synthetic-operator` identity while the demo is explicitly enabled. Requires a "
        "same-origin `Origin` header. Returns the display identity only; the raw session "
        "and CSRF tokens are set as `dda_operator_session` (HTTP-only) and "
        "`dda_operator_csrf` (readable) cookies, both SameSite=Lax, Path=/, with the "
        "configured max age, Secure only on HTTPS."
    ),
)
async def create_operator_session(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    payload: OperatorSessionInput,
) -> OperatorSessionResponse:
    if not _is_same_origin(request):
        raise HTTPException(status_code=403, detail="same-origin sign-in required")
    settings = operator_settings(request)
    try:
        issued = await OperatorSessionService(session, settings).issue(
            payload.operator_id
        )
    except OperatorSignInError:
        raise HTTPException(
            status_code=403, detail="operator sign-in is not allowed"
        ) from None
    except OperatorSessionError:
        raise HTTPException(
            status_code=500, detail="operator session storage failed"
        ) from None
    secure = request.url.scheme == "https"
    max_age = settings.operator_session_ttl_seconds
    response.set_cookie(
        SESSION_COOKIE,
        issued.session_token,
        max_age=max_age,
        path="/",
        secure=secure,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        CSRF_COOKIE,
        issued.csrf_token,
        max_age=max_age,
        path="/",
        secure=secure,
        httponly=False,
        samesite="lax",
    )
    principal = issued.principal
    return OperatorSessionResponse(
        operator_id=principal.operator_id,
        role=principal.role,
        expires_at=principal.expires_at,
    )


@router.delete(
    "",
    operation_id="delete_operator_session",
    status_code=204,
    summary="Sign out the operator and revoke the server-side session",
    description=(
        "Requires the authenticated `dda_operator_session` cookie and the `x-operator-csrf` "
        "header matching the session's stored CSRF secret. Revokes the server-side session "
        "record so the token can never authenticate again, and clears both the "
        "`dda_operator_session` and `dda_operator_csrf` cookies."
    ),
)
async def delete_operator_session(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[OperatorPrincipal, Depends(require_operator_csrf)],
) -> None:
    token = request.cookies.get(SESSION_COOKIE)
    if token is None:
        # require_operator already rejected this; fail closed anyway.
        raise HTTPException(
            status_code=401, detail="operator session authentication required"
        )
    try:
        await OperatorSessionService(session, operator_settings(request)).revoke(token)
    except OperatorAuthenticationError:
        raise HTTPException(
            status_code=401, detail="operator session authentication required"
        ) from None
    except OperatorSessionError:
        raise HTTPException(
            status_code=500, detail="operator session storage failed"
        ) from None
    secure = request.url.scheme == "https"
    response.delete_cookie(
        SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="lax"
    )
    response.delete_cookie(
        CSRF_COOKIE, path="/", secure=secure, httponly=False, samesite="lax"
    )
