import base64
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from dda_call_center import security
from dda_call_center.security import (
    OIDCCallback,
    OIDCError,
    OIDCState,
    create_oidc_state,
    validate_oidc_callback,
    verify_hmac_sha256,
)


def _signature(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _callback(stored: OIDCState, **overrides: str) -> OIDCCallback:
    values = {
        "code": "synthetic-authorization-code",
        "state": stored.state,
        "nonce": stored.nonce,
        "code_verifier": stored.code_verifier,
        "redirect_uri": stored.redirect_uri,
    }
    values.update(overrides)
    return OIDCCallback.model_validate(values)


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

    expected_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(stored.code_verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert stored.call_id == call_id
    assert stored.state != other.state
    assert stored.nonce != other.nonce
    assert stored.code_verifier != other.code_verifier
    assert 43 <= len(stored.code_verifier) <= 128
    assert stored.code_challenge == expected_challenge
    assert stored.code_challenge != stored.code_verifier
    assert stored.expires_at == now + timedelta(minutes=5)


def test_oidc_callback_success_consumes_state_and_replay_fails() -> None:
    stored = create_oidc_state(uuid4())
    callback = _callback(stored)

    assert validate_oidc_callback(callback, stored) is None
    with pytest.raises(OIDCError) as error:
        validate_oidc_callback(callback, stored)

    message = str(error.value)
    assert callback.state not in message
    assert callback.nonce not in message
    assert callback.code_verifier not in message


def test_oidc_nonce_mismatch_fails_without_consuming_valid_state() -> None:
    stored = create_oidc_state(uuid4())

    with pytest.raises(OIDCError):
        validate_oidc_callback(_callback(stored, nonce="synthetic-wrong-nonce"), stored)

    assert validate_oidc_callback(_callback(stored), stored) is None


def test_oidc_state_from_another_call_fails() -> None:
    call_a_state = create_oidc_state(uuid4())
    call_b_state = create_oidc_state(uuid4())

    with pytest.raises(OIDCError):
        validate_oidc_callback(_callback(call_a_state), call_b_state)


def test_oidc_pkce_verifier_and_redirect_uri_mismatches_fail() -> None:
    stored = create_oidc_state(uuid4())

    with pytest.raises(OIDCError):
        validate_oidc_callback(
            _callback(
                stored, code_verifier="synthetic-wrong-verifier".ljust(43, "x")
            ),
            stored,
        )
    with pytest.raises(OIDCError):
        validate_oidc_callback(
            _callback(stored, redirect_uri="https://attacker.invalid/callback"), stored
        )

    assert validate_oidc_callback(_callback(stored), stored) is None


def test_oidc_state_expires_at_the_exact_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = create_oidc_state(uuid4())
    monkeypatch.setattr(security, "_now", lambda: stored.expires_at)

    with pytest.raises(OIDCError):
        validate_oidc_callback(_callback(stored), stored)
