"""Hashed single-use call-context tokens, call sessions, and signed survey links."""

import base64
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn
from uuid import UUID

from db import get_session_maker, metadata
from db.models.dda_call_center import CallContextToken
from db.models.dda_call_center import CallSession as CallSessionRow
from dda_call_center.models import CallSession
from env.dda_call_center import Settings
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

_CONTEXT_TOKEN_TTL = timedelta(minutes=5)
_CALL_SESSION_TTL = timedelta(minutes=15)
_SURVEY_TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60
_SURVEY_TOKEN_VERSION = "v1"
_CALL_SESSION_ACTIONS = (
    "list_caller_tickets",
    "get_ticket_details",
    "create_ticket",
    "update_ticket",
    "escalate_ticket",
    "record_closure_response",
    "transfer_call",
    "hang_up",
)


class InvalidTokenError(ValueError):
    """A token is malformed, invalid, expired, replayed, or already consumed."""


class TokenStorageError(RuntimeError):
    """The token store failed; the message deliberately contains no credential material."""


def _now() -> datetime:
    return datetime.now(UTC)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _base64url_decode(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.b64decode(padded, altchars=b"-_", validate=True)


def _reject_survey_token() -> NoReturn:
    raise InvalidTokenError("invalid or expired survey token") from None


def _survey_signing_key() -> bytes:
    settings = Settings.from_env()
    secret = settings.survey_signing_key
    if secret is None:
        raise InvalidTokenError("survey signing is not configured")
    return secret.get_secret_value().encode("utf-8", "surrogatepass")


async def issue_context_token(call_id: UUID) -> str:
    """Issue a high-entropy context token; persist only its SHA-256 hash."""

    token = secrets.token_urlsafe(32)
    now = _now()
    try:
        async with get_session_maker()() as db_session:
            db_session.add(
                CallContextToken(
                    token_hash=_digest(token),
                    call_id=call_id,
                    expires_at=now + _CONTEXT_TOKEN_TTL,
                )
            )
            await db_session.commit()
    except SQLAlchemyError:
        raise TokenStorageError("context token storage failed") from None
    return token


async def consume_context_token(token: str) -> CallSession:
    """Atomically consume a context token and create its short-lived call session.

    The conditional UPDATE checks the hash, expiry, and unconsumed state while holding the row lock.
    Session insertion shares that transaction, so concurrent or replayed consumption cannot create a
    second session. Only the random session ID's hash is persisted.
    """

    now = _now()
    session_id = secrets.token_urlsafe(32)
    expires_at = now + _CALL_SESSION_TTL
    columns = metadata.tables["call_context_tokens"].c
    try:
        async with get_session_maker()() as db_session:
            async with db_session.begin():
                result = await db_session.execute(
                    update(CallContextToken)
                    .where(columns.token_hash == _digest(token))
                    .where(columns.consumed_at.is_(None))
                    .where(columns.expires_at > now)
                    .values(consumed_at=now)
                    .returning(columns.call_id, columns.expires_at)
                )
                row = result.first()
                if row is None:
                    raise InvalidTokenError(
                        "invalid, expired, or already used context token"
                    )
                call_id, token_expiry = row
                if token_expiry.tzinfo is None or now >= token_expiry.astimezone(UTC):
                    raise InvalidTokenError(
                        "invalid, expired, or already used context token"
                    )
                db_session.add(
                    CallSessionRow(
                        session_id_hash=_digest(session_id),
                        call_id=call_id,
                        expires_at=expires_at,
                        allowed_actions=list(_CALL_SESSION_ACTIONS),
                    )
                )
    except InvalidTokenError:
        raise
    except SQLAlchemyError:
        raise TokenStorageError("context token storage failed") from None

    return CallSession(
        call_id=call_id,
        session_id=session_id,
        expires_at=expires_at,
        allowed_actions=_CALL_SESSION_ACTIONS,
    )


def sign_survey_token(call_id: UUID) -> str:
    """Return a compact, versioned HMAC-SHA256 token with exact issue/expiry times."""

    issued_at = int(_now().timestamp())
    payload = {
        "call_id": str(call_id),
        "iat": issued_at,
        "exp": issued_at + _SURVEY_TOKEN_TTL_SECONDS,
    }
    encoded_payload = _base64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{_SURVEY_TOKEN_VERSION}.{encoded_payload}".encode("ascii")
    signature = hmac.new(_survey_signing_key(), signing_input, hashlib.sha256).digest()
    return f"{_SURVEY_TOKEN_VERSION}.{encoded_payload}.{_base64url_encode(signature)}"


def _decode_survey_payload(encoded_payload: str) -> dict[str, Any]:
    try:
        payload = json.loads(_base64url_decode(encoded_payload))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        _reject_survey_token()
    if not isinstance(payload, dict) or set(payload) != {"call_id", "iat", "exp"}:
        _reject_survey_token()
    return payload


def verify_survey_token(token: str) -> UUID:
    """Verify signature, shape, call binding, and the exact expiration boundary."""

    try:
        version, encoded_payload, encoded_signature = token.split(".")
    except ValueError:
        _reject_survey_token()
    if version != _SURVEY_TOKEN_VERSION:
        _reject_survey_token()
    try:
        supplied_signature = _base64url_decode(encoded_signature)
    except (ValueError, UnicodeDecodeError):
        _reject_survey_token()
    if len(supplied_signature) != hashlib.sha256().digest_size:
        _reject_survey_token()
    try:
        signing_input = f"{version}.{encoded_payload}".encode("ascii")
    except UnicodeEncodeError:
        _reject_survey_token()
    expected_signature = hmac.new(
        _survey_signing_key(), signing_input, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(expected_signature, supplied_signature):
        _reject_survey_token()

    payload = _decode_survey_payload(encoded_payload)
    call_id_value = payload["call_id"]
    issued_at = payload["iat"]
    expires_at = payload["exp"]
    if (
        not isinstance(call_id_value, str)
        or type(issued_at) is not int
        or type(expires_at) is not int
        or expires_at <= issued_at
    ):
        _reject_survey_token()
    try:
        call_id = UUID(call_id_value)
    except (ValueError, AttributeError):
        _reject_survey_token()
    now = int(_now().timestamp())
    if issued_at > now or now >= expires_at:
        _reject_survey_token()
    return call_id
