"""UAEPASS OIDC token exchange and ID-token validation (plan task 5, hardened).

The adapter is environment-configured — client id, secret, token endpoint, and JWKS endpoint come
from `Settings` — and its transport is injected, so tests run against a fake transport serving a synthetic JWKS and locally signed ID tokens; no real network request is ever
made. `exchange_code` returns the raw payload; `validate_identity` validates the ID token's
signature (JWKS key selected by `kid`), issuer, audience, expiry, and the stored nonce with PyJWT
before any profile field is trusted. Any userinfo used must carry a `sub` matching the validated
ID token. All failures raise value-free `GatewayResponseError`s.
"""

import hmac
from collections.abc import Mapping
from typing import Any, NoReturn, Protocol

import jwt
from dda_call_center.adapters.base import GatewayResponseError
from dda_call_center.models import (
    OIDCIdentityExpectation,
    OIDCTokenResult,
    VerifiedIdentity,
)
from env.dda_call_center import Settings, require_absolute_uri
from jwt.exceptions import PyJWTError

# Asymmetric algorithms only: a symmetric "key" must never be accepted for ID-token verification.
_ALLOWED_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512"}
)
_REQUIRED_CLAIMS = ["exp", "iat", "sub", "iss", "aud"]


class UaePassConfigurationError(ValueError):
    """The UAEPASS adapter is not configured. The message carries no credential values."""


class OIDCTokenTransport(Protocol):
    """HTTP egress for the token endpoint and the JWKS document; the only network surface."""

    async def post_form(self, url: str, form: dict[str, str]) -> Mapping[str, Any]: ...

    async def get_json(self, url: str) -> Mapping[str, Any]: ...


def _reject_validation() -> NoReturn:
    raise GatewayResponseError("ID token validation failed") from None


def _secure_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(
        left.encode("utf-8", "surrogatepass"), right.encode("utf-8", "surrogatepass")
    )


def _optional_str(claims: Mapping[str, Any], key: str) -> str | None:
    value = claims.get(key)
    return value if isinstance(value, str) and value else None


class UaePassAdapter:
    """Exchanges codes and validates ID tokens against the provider's JWKS."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        token_endpoint: str,
        jwks_endpoint: str,
        transport: OIDCTokenTransport,
    ) -> None:
        if not client_id or not client_secret:
            raise UaePassConfigurationError("UAEPASS authentication is not configured")
        self._client_id = client_id
        self._client_secret = client_secret
        self._token_endpoint = require_absolute_uri(token_endpoint)
        self._jwks_endpoint = require_absolute_uri(jwks_endpoint)
        self._transport = transport
        self._jwks_cache: jwt.PyJWKSet | None = None

    @classmethod
    def from_settings(
        cls, settings: Settings, *, transport: OIDCTokenTransport
    ) -> "UaePassAdapter":
        secret = settings.uaepass_client_secret
        if (
            settings.uaepass_client_id is None
            or secret is None
            or settings.uaepass_token_endpoint is None
            or settings.uaepass_jwks_endpoint is None
        ):
            raise UaePassConfigurationError("UAEPASS authentication is not configured")
        return cls(
            client_id=settings.uaepass_client_id,
            client_secret=secret.get_secret_value(),
            token_endpoint=settings.uaepass_token_endpoint,
            jwks_endpoint=settings.uaepass_jwks_endpoint,
            transport=transport,
        )

    async def exchange_code(
        self, code: str, verifier: str, redirect_uri: str
    ) -> OIDCTokenResult:
        """Exchange the code with the stored verifier and the registered redirect URI."""

        try:
            require_absolute_uri(redirect_uri)
        except ValueError:
            raise GatewayResponseError("ID token validation failed") from None
        payload = await self._transport.post_form(
            self._token_endpoint,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code_verifier": verifier,
            },
        )
        id_token = payload.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise GatewayResponseError("UAEPASS token payload carries no ID token")
        access_token = payload.get("access_token")
        userinfo = payload.get("userinfo")
        return OIDCTokenResult(
            id_token=id_token,
            access_token=access_token
            if isinstance(access_token, str) and access_token
            else None,
            userinfo=userinfo if isinstance(userinfo, dict) else None,
        )

    async def validate_identity(
        self, token: OIDCTokenResult, expected: OIDCIdentityExpectation
    ) -> VerifiedIdentity:
        """Validate the ID token, then build the identity from validated claims only."""

        jwks = await self._jwks()
        key = self._select_key(jwks, token.id_token)
        try:
            claims = jwt.decode(
                token.id_token,
                key=key.key,
                algorithms=[key.algorithm_name],
                audience=expected.audience,
                issuer=expected.issuer,
                options={"require": _REQUIRED_CLAIMS},
            )
        except PyJWTError:
            _reject_validation()
        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not _secure_equal(nonce, expected.nonce):
            _reject_validation()
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            _reject_validation()
        userinfo = token.userinfo
        if userinfo is not None and userinfo.get("sub") != subject:
            # Userinfo is only usable when it belongs to the validated ID token subject.
            _reject_validation()
        profile = userinfo if userinfo is not None else {}
        return VerifiedIdentity(
            subject=subject,
            full_name=_optional_str(claims, "name") or _optional_str(profile, "name"),
            email=_optional_str(claims, "email") or _optional_str(profile, "email"),
            phone_number=_optional_str(claims, "phone_number")
            or _optional_str(profile, "phone_number"),
        )

    def _select_key(self, jwks: jwt.PyJWKSet, id_token: str) -> jwt.PyJWK:
        try:
            header = jwt.get_unverified_header(id_token)
        except PyJWTError:
            _reject_validation()
        kid = header.get("kid")
        for key in jwks.keys:
            if key.key_id == kid and key.algorithm_name in _ALLOWED_ALGORITHMS:
                return key
        _reject_validation()

    async def _jwks(self) -> jwt.PyJWKSet:
        if self._jwks_cache is None:
            document = await self._transport.get_json(self._jwks_endpoint)
            try:
                self._jwks_cache = jwt.PyJWKSet.from_dict(dict(document))
            except (PyJWTError, ValueError, TypeError, KeyError):
                raise GatewayResponseError("ID token validation failed") from None
        return self._jwks_cache
