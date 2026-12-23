"""UAEPASS authentication service (plan task 5, hardened).

`begin_uaepass(call_id)` persists a short-lived state record in the shared store and returns the
single-use authorization link the caller receives by SMS. One active state is allowed per call, and
a new flow is refused when the call already has a verified identity.

`complete_uaepass(callback)` accepts only `code` and `state` from the browser. It atomically claims
the stored row, exchanges the code outside any database transaction with the stored PKCE verifier
and registered redirect URI, validates the ID token (signature, issuer, audience, expiry, stored
nonce) through the gateway, and only then finalizes: consumption plus identity insertion in one
transaction. Any provider, validation, or finalization failure releases the claim so the same
callback remains retryable; claim expiry recovers interrupted workers.

An absolute registered `OIDC_REDIRECT_URI` is required: an unset or relative value blocks the flow
instead of falling back to a relative default. The ANI never participates in authentication.
"""

from datetime import datetime
from urllib.parse import urlencode
from uuid import UUID

from db import metadata
from db.models.dda_call_center import CallIdentity
from dda_call_center.adapters.base import UaePassGateway
from dda_call_center.models import (
    DTO,
    OIDCIdentityExpectation,
    OIDCStateRecord,
    VerifiedIdentity,
)
from dda_call_center.security import OIDCCallback, create_oidc_state
from dda_call_center.services.oidc_state_store import (
    IdentityAlreadyVerifiedError,
    OIDCStateStore,
    OIDCStateStoreError,
    digest_state,
)
from env.dda_call_center import Settings, require_absolute_uri
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

_OIDC_SCOPE = "openid"


class AuthConfigurationError(RuntimeError):
    """The authentication flow is not configured. The message carries no credential values."""


class AuthStorageError(RuntimeError):
    """A service-level persistence check failed; the message carries no credential material."""


class AuthLink(DTO):
    """The single-use HTTPS authorization link sent to the caller by SMS."""

    url: str = Field(min_length=1)
    expires_at: datetime


class AuthenticationService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        uaepass: UaePassGateway,
    ) -> None:
        self._session = session
        self._settings = settings
        self._uaepass = uaepass
        self._states = OIDCStateStore(session)

    async def begin_uaepass(self, call_id: UUID) -> AuthLink:
        """Persist a fresh single-use state record and return its authorization link."""

        redirect_uri = self._settings.oidc_redirect_uri
        authorization_endpoint = self._settings.uaepass_authorization_endpoint
        client_id = self._settings.uaepass_client_id
        if redirect_uri is None or authorization_endpoint is None or client_id is None:
            raise AuthConfigurationError("UAEPASS authentication is not configured")
        try:
            require_absolute_uri(redirect_uri)
            require_absolute_uri(authorization_endpoint)
        except ValueError:
            raise AuthConfigurationError(
                "UAEPASS authentication is not configured"
            ) from None

        # A new authentication flow cannot replace an already verified identity.
        identity_columns = metadata.tables["call_identities"].c
        try:
            result = await self._session.execute(
                select(CallIdentity).where(identity_columns.call_id == call_id)
            )
        except SQLAlchemyError:
            await self._session.rollback()
            raise AuthStorageError("identity storage failed") from None
        if result.scalar_one_or_none() is not None:
            raise IdentityAlreadyVerifiedError(
                "the call already has a verified identity"
            )

        state = create_oidc_state(call_id)
        await self._states.create(
            OIDCStateRecord(
                call_id=call_id,
                state_hash=digest_state(state.state),
                nonce=state.nonce,
                code_verifier=state.code_verifier,
                redirect_uri=redirect_uri,
                expires_at=state.expires_at,
            )
        )
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": _OIDC_SCOPE,
                "state": state.state,
                "nonce": state.nonce,
                "code_challenge": state.code_challenge,
                "code_challenge_method": "S256",
            }
        )
        separator = "&" if "?" in authorization_endpoint else "?"
        return AuthLink(
            url=f"{authorization_endpoint}{separator}{query}",
            expires_at=state.expires_at,
        )

    async def complete_uaepass(self, callback: OIDCCallback) -> VerifiedIdentity:
        """Claim the state, exchange and validate outside the DB transaction, then finalize.

        The exchange uses the stored verifier and redirect URI from the claim, never
        browser-supplied values. Any failure between claim and finalize releases the claim so the
        same callback stays retryable; a failed release still leaves claim expiry to recover the
        row.
        """

        issuer = self._settings.uaepass_issuer
        audience = self._settings.uaepass_client_id
        if issuer is None or audience is None:
            raise AuthConfigurationError("UAEPASS authentication is not configured")
        try:
            require_absolute_uri(issuer)
        except ValueError:
            raise AuthConfigurationError(
                "UAEPASS authentication is not configured"
            ) from None

        claim = await self._states.claim_valid(callback)
        try:
            token = await self._uaepass.exchange_code(
                callback.code, claim.code_verifier, claim.redirect_uri
            )
            identity = await self._uaepass.validate_identity(
                token,
                OIDCIdentityExpectation(
                    issuer=issuer, audience=audience, nonce=claim.nonce
                ),
            )
            return await self._states.finalize(claim, identity)
        except Exception:
            try:
                await self._states.release(claim)
            except OIDCStateStoreError:
                # The claim expiry still recovers the row for a later retry.
                pass
            raise
