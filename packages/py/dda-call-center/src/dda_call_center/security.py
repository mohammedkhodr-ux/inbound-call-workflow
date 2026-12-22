"""Webhook and UAEPASS OIDC security primitives.

Secrets and callback credentials are excluded from model representations. Validation failures use
one value-free error so callers cannot accidentally log states, nonces, codes, or PKCE verifiers.
"""

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import NoReturn
from uuid import UUID

from dda_call_center.models import DTO
from pydantic import Field, PrivateAttr

OIDC_REDIRECT_URI = "/auth/uaepass/callback"
_OIDC_STATE_TTL = timedelta(minutes=5)


class OIDCError(ValueError):
    """The OIDC callback is invalid, expired, or replayed."""


class OIDCState(DTO):
    """Server-side state for one authorization attempt.

    The caller persists and passes the same instance to callback validation. Its private consumption
    guard makes validation atomic within the process; a distributed deployment must persist that
    guard with the rest of the state in the authentication service.
    """

    call_id: UUID
    state: str = Field(min_length=1, repr=False)
    nonce: str = Field(min_length=1, repr=False)
    code_verifier: str = Field(min_length=43, max_length=128, repr=False)
    code_challenge: str = Field(min_length=43, max_length=43, repr=False)
    redirect_uri: str = Field(default=OIDC_REDIRECT_URI, min_length=1)
    expires_at: datetime
    _consumed: bool = PrivateAttr(default=False)
    _consume_lock: Lock = PrivateAttr(default_factory=Lock)


class OIDCCallback(DTO):
    """Validated callback values, including the ID-token nonce and stored PKCE verifier."""

    code: str = Field(min_length=1, repr=False)
    state: str = Field(min_length=1, repr=False)
    nonce: str = Field(min_length=1, repr=False)
    code_verifier: str = Field(min_length=43, max_length=128, repr=False)
    redirect_uri: str = Field(min_length=1)


def _now() -> datetime:
    return datetime.now(UTC)


def _secure_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(
        left.encode("utf-8", "surrogatepass"),
        right.encode("utf-8", "surrogatepass"),
    )


def _reject_oidc_callback() -> NoReturn:
    raise OIDCError("OIDC callback validation failed") from None


def verify_hmac_sha256(raw_body: bytes, secret: str, header: str) -> bool:
    """Verify a `sha256=<hex>` HMAC against the unmodified request body.

    Malformed credentials simply fail closed. Digest bytes are compared with hmac.compare_digest,
    and no credential material is included in an exception or log message.
    """

    if not secret or not header.startswith("sha256="):
        return False
    encoded_digest = header.removeprefix("sha256=")
    if len(encoded_digest) != 64:
        return False
    try:
        supplied_digest = bytes.fromhex(encoded_digest)
    except ValueError:
        return False
    if len(supplied_digest) != hashlib.sha256().digest_size:
        return False
    expected_digest = hmac.new(
        secret.encode("utf-8", "surrogatepass"), raw_body, hashlib.sha256
    ).digest()
    return hmac.compare_digest(expected_digest, supplied_digest)


def create_oidc_state(call_id: UUID) -> OIDCState:
    """Create short-lived state, nonce, and an S256 PKCE pair for one call."""

    code_verifier = secrets.token_urlsafe(64)
    code_challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    return OIDCState(
        call_id=call_id,
        state=secrets.token_urlsafe(32),
        nonce=secrets.token_urlsafe(32),
        code_verifier=code_verifier,
        code_challenge=code_challenge,
        expires_at=_now() + _OIDC_STATE_TTL,
    )


def validate_oidc_callback(callback: OIDCCallback, stored: OIDCState) -> None:
    """Validate state, nonce, PKCE, redirect URI, and expiry, then consume the state.

    The consumption check and mark share one lock. Failed validations do not consume an otherwise
    valid state; every successful state can be used only once. All failures are value-free.
    """

    with stored._consume_lock:
        if stored._consumed or stored.expires_at.tzinfo is None:
            _reject_oidc_callback()
        if _now() >= stored.expires_at.astimezone(UTC):
            _reject_oidc_callback()
        expected_challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(
                    callback.code_verifier.encode("utf-8", "surrogatepass")
                ).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        checks = (
            _secure_equal(callback.state, stored.state),
            _secure_equal(callback.nonce, stored.nonce),
            _secure_equal(callback.code_verifier, stored.code_verifier),
            _secure_equal(expected_challenge, stored.code_challenge),
            _secure_equal(callback.redirect_uri, stored.redirect_uri),
        )
        if not all(checks):
            _reject_oidc_callback()
        object.__setattr__(stored, "_consumed", True)
