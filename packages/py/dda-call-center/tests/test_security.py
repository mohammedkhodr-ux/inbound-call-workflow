"""Task 3/5 security primitives: raw-body HMAC, OIDC generation material, and the slim callback.

The browser callback carries only `code` and `state` (extra fields are forbidden at the DTO level);
the PKCE verifier, nonce, and registered redirect URI stay server-side. Task 3's in-process
`validate_oidc_callback` consumption path is superseded by the shared store's atomic
claim/finalize/release (tested in test_oidc_state_store.py) and no longer exists here.
"""

import base64
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from dda_call_center import security
from dda_call_center.security import (
    OIDCCallback,
    create_oidc_state,
    verify_hmac_sha256,
)
from pydantic import ValidationError


def _signature(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_hmac_uses_the_raw_body_and_rejects_a_one_byte_change() -> None:
    body = b'{"event":"call_ended","session_id":"synthetic"}'
    secret = "synthetic-webhook-secret-with-at-least-32-bytes"
    header = _signature(body, secret)

    assert verify_hmac_sha256(body, secret, header) is True
    changed = bytearray(body)
    changed[0] ^= 1
    assert verify_hmac_sha256(bytes(changed), secret, header) is False
    assert verify_hmac_sha256(body, "a-different-synthetic-secret", header) is False


@pytest.mark.parametrize(
    "header",
    [
        "",
        "synthetic-not-a-digest",
        "sha256=xyz",
        "sha256=" + "0" * 63,
        "sha256=" + "0" * 65,
        "sha512=" + "0" * 64,
    ],
)
def test_hmac_rejects_malformed_headers_without_raising(header: str) -> None:
    assert verify_hmac_sha256(b"synthetic", "synthetic-secret", header) is False


def test_oidc_state_has_secure_random_values_and_s256_pkce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_id = uuid4()
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(security, "_now", lambda: now)

    stored = create_oidc_state(call_id)
    other = create_oidc_state(call_id)

    expected_challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(stored.code_verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    assert stored.call_id == call_id
    assert stored.state != other.state
    assert stored.nonce != other.nonce
    assert stored.code_verifier != other.code_verifier
    assert 43 <= len(stored.code_verifier) <= 128
    assert stored.code_challenge == expected_challenge
    assert stored.code_challenge != stored.code_verifier
    assert stored.expires_at == now + timedelta(minutes=5)


def test_the_callback_dto_contains_only_code_and_state() -> None:
    """Browser-supplied verifier, nonce, or redirect-uri fields are forbidden, not ignored."""

    with pytest.raises(ValidationError):
        OIDCCallback.model_validate(
            {
                "code": "synthetic-code",
                "state": "synthetic-state",
                "nonce": "browser-supplied-nonce",
                "code_verifier": "x" * 43,
                "redirect_uri": "https://attacker.invalid/callback",
            }
        )
    with pytest.raises(ValidationError):
        OIDCCallback.model_validate({"code": "synthetic-code"})
    with pytest.raises(ValidationError):
        OIDCCallback.model_validate({"state": "synthetic-state"})

    callback = OIDCCallback.model_validate(
        {"code": "synthetic-code", "state": "synthetic-state"}
    )
    assert callback.code == "synthetic-code"
    assert callback.state == "synthetic-state"
    assert set(type(callback).model_fields) == {"code", "state"}


def test_the_superseded_in_process_callback_path_is_gone() -> None:
    """No second callback path may survive next to the store's claim/finalize/release."""

    assert not hasattr(security, "validate_oidc_callback")
    assert not hasattr(security, "OIDC_REDIRECT_URI")
