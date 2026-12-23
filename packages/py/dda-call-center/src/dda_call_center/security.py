"""Webhook HMAC and UAEPASS OIDC generation primitives.

The browser callback carries only `code` and `state`; the PKCE verifier, nonce, and registered
redirect URI stay server-side and are persisted through `OIDCStateRecord`. Task 3's in-process
`validate_oidc_callback` consumption path is superseded by the shared store's atomic
claim/finalize/release (`dda_call_center.services.oidc_state_store`), so no second callback path
exists here. Secrets and callback credentials are excluded from model representations, and
validation failures use one value-free error so callers cannot log states, nonces, codes, or
PKCE verifiers.
"""

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from dda_call_center.models import DTO
from pydantic import ConfigDict, Field

_OIDC_STATE_TTL = timedelta(minutes=5)


class OIDCError(ValueError):
    """The OIDC callback is invalid, expired, claimed by another worker, or replayed."""


class OIDCCallback(DTO):
    """The browser callback: only the authorization code and the state.

    Extra fields are forbidden, not ignored: a browser-supplied nonce, PKCE verifier, or redirect
    URI is invalid input, because all three stay server-side.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1, repr=False)
    state: str = Field(min_length=1, repr=False)


class OIDCState(DTO):
    """Server-side generation material for one authorization attempt.

    The service persists these values through `OIDCStateRecord`; consumption lives in the shared
    store, not in this object.
    """

    call_id: UUID
    state: str = Field(min_length=1, repr=False)
    nonce: str = Field(min_length=1, repr=False)
    code_verifier: str = Field(min_length=43, max_length=128, repr=False)
    code_challenge: str = Field(min_length=43, max_length=43, repr=False)
    expires_at: datetime


def _now() -> datetime:
    return datetime.now(UTC)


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
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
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
