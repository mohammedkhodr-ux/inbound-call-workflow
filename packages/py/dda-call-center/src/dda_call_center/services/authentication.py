"""UAEPASS authentication service (plan task 5).

`begin_uaepass(call_id)` creates a short-lived OIDC state record in the shared store and returns
the single-use authorization link the caller receives by SMS. `complete_uaepass(callback)` consumes
the shared row through `OIDCStateStore.consume_valid` — which validates state, nonce, PKCE, the
absolute redirect URI and expiry, and allows exactly one success across workers — then exchanges
the authorization code with the stored verifier and only then persists the verified identity.

An absolute registered `OIDC_REDIRECT_URI` is required: an unset or relative value blocks the flow
instead of falling back to a relative default. The ANI never participates in authentication.
"""

from datetime import UTC, datetime
from uuid import UUID
from urllib.parse import urlencode

from db import metadata
from db.models.dda_call_center import CallIdentity
from dda_call_center.adapters.base import UaePassGateway
from dda_call_center.models import DTO, VerifiedIdentity
from dda_call_center.security import OIDCCallback, create_oidc_state
from dda_call_center.services.oidc_state_store import (
    OIDCStateRecord,
    OIDCStateStore,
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
    """Persisting the verified identity failed; the message carries no credential material."""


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
        """Consume the shared state row, exchange the code, then persist the verified identity.

        The exchange uses the verifier from the consumed record, never a caller-supplied value.
        Identity is persisted only after the exchange succeeds; a failed exchange leaves no
        identity behind.
        """

        record = await self._states.consume_valid(callback)
        identity = await self._uaepass.exchange_code(
            callback.code, record.code_verifier
        )
        authenticated_at = datetime.now(UTC)
        await self._persist_identity(record.call_id, identity, authenticated_at)
        return identity.model_copy(update={"authenticated_at": authenticated_at})

    async def _persist_identity(
        self, call_id: UUID, identity: VerifiedIdentity, authenticated_at: datetime
    ) -> None:
        # Column expressions come from the metadata table, not the model class: without the
        # SQLAlchemy mypy plugin a model attribute compares as its Python type, not a column.
        columns = metadata.tables["call_identities"].c
        try:
            result = await self._session.execute(
                select(CallIdentity).where(columns.call_id == call_id)
            )
            row: CallIdentity | None = result.scalar_one_or_none()
            if row is None:
                self._session.add(
                    CallIdentity(
                        call_id=call_id,
                        subject=identity.subject,
                        full_name=identity.full_name,
                        email=identity.email,
                        phone_number=identity.phone_number,
                        authenticated_at=authenticated_at,
                    )
                )
            else:
                # A second valid link for the same call refreshes the verified profile.
                row.subject = identity.subject
                row.full_name = identity.full_name
                row.email = identity.email
                row.phone_number = identity.phone_number
                row.authenticated_at = authenticated_at
            await self._session.commit()
        except SQLAlchemyError:
            await self._session.rollback()
            raise AuthStorageError("identity storage failed") from None
