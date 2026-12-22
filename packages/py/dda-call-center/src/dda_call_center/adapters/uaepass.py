"""UAEPASS OIDC token exchange (plan task 5).

The adapter is environment-configured — client id, secret, token endpoint and the absolute
registered redirect URI come from `Settings` — and its transport is injected, so tests run against
a fake transport and no real network request is ever made. A production transport (an HTTP client
posting the token form) is wired at deployment time, behind the pilot's credential gates.
"""

from collections.abc import Mapping
from typing import Any, Protocol

from dda_call_center.adapters.base import GatewayResponseError
from dda_call_center.models import VerifiedIdentity
from env.dda_call_center import Settings, require_absolute_uri


class UaePassConfigurationError(ValueError):
    """The UAEPASS adapter is not configured. The message carries no credential values."""


class OIDCTokenTransport(Protocol):
    """Posts a token-endpoint form and returns the JSON payload; the only network egress point."""

    async def post_form(self, url: str, form: dict[str, str]) -> Mapping[str, Any]: ...


class UaePassAdapter:
    """Exchanges an authorization code and PKCE verifier for a verified identity."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        token_endpoint: str,
        redirect_uri: str,
        transport: OIDCTokenTransport,
    ) -> None:
        if not client_id or not client_secret:
            raise UaePassConfigurationError("UAEPASS authentication is not configured")
        self._client_id = client_id
        self._client_secret = client_secret
        self._token_endpoint = require_absolute_uri(token_endpoint)
        self._redirect_uri = require_absolute_uri(redirect_uri)
        self._transport = transport

    @classmethod
    def from_settings(
        cls, settings: Settings, *, transport: OIDCTokenTransport
    ) -> "UaePassAdapter":
        secret = settings.uaepass_client_secret
        if (
            settings.uaepass_client_id is None
            or secret is None
            or settings.uaepass_token_endpoint is None
            or settings.oidc_redirect_uri is None
        ):
            raise UaePassConfigurationError("UAEPASS authentication is not configured")
        return cls(
            client_id=settings.uaepass_client_id,
            client_secret=secret.get_secret_value(),
            token_endpoint=settings.uaepass_token_endpoint,
            redirect_uri=settings.oidc_redirect_uri,
            transport=transport,
        )

    async def exchange_code(self, code: str, verifier: str) -> VerifiedIdentity:
        """Exchange the code with the stored verifier; a payload without a subject is rejected."""

        payload = await self._transport.post_form(
            self._token_endpoint,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect_uri,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code_verifier": verifier,
            },
        )
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise GatewayResponseError("UAEPASS token payload carries no subject")
        return VerifiedIdentity(
            subject=subject,
            full_name=_optional_str(payload, "name"),
            email=_optional_str(payload, "email"),
            phone_number=_optional_str(payload, "phone_number"),
        )


def _optional_str(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None
