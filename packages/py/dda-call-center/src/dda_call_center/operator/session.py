"""Operator sessions: random bearer tokens, SHA-256 lookups, and CSRF secrets (plan task 3).

The service mints 32-byte random session and CSRF tokens and persists only their SHA-256
hashes through the Task 2 repository, so a database read never yields a usable credential.
Authentication fails closed on unknown, expired, or revoked records and on any role but
`operator`; CSRF validation re-reads the server record and compares hashes in constant time.
Raw tokens are returned only inside :class:`IssuedOperatorSession`, whose raw fields are
hidden from reprs, and never appear in an error message. All failures are value-free.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from db.models.operator_session import OperatorSession as OperatorSessionRow
from dda_call_center.models import DTO
from dda_call_center.operator.models import OperatorSessionRecord
from dda_call_center.operator.repository import OperatorRepository
from env.dda_call_center import Settings
from pydantic import Field, field_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

# The single allowlisted demo identity (plan global constraints): no other operator_id can
# ever be issued a session, and only while the demo is explicitly enabled.
DEMO_OPERATOR_ID = "synthetic-operator"
OPERATOR_ROLE = "operator"
_TOKEN_BYTES = 32


class OperatorSessionError(RuntimeError):
    """An operator session failure with a deliberately value-free message."""


class OperatorSignInError(OperatorSessionError):
    """Sign-in was refused: the demo is disabled or the identity is not allowlisted."""


class OperatorAuthenticationError(OperatorSessionError):
    """The session token is unknown, expired, or revoked."""


class OperatorAuthorizationError(OperatorSessionError):
    """The session authenticated, but its role is not the operator role."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _digest(token: str) -> str:
    """The only form of a raw token that is persisted or looked up."""

    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def _new_token() -> str:
    return secrets.token_urlsafe(_TOKEN_BYTES)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


class OperatorPrincipal(DTO):
    """The authenticated operator identity a secured route may rely on."""

    session_id: UUID
    operator_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def _expiry_is_aware(cls, value: datetime) -> datetime:
        return _aware(value)


class IssuedOperatorSession(DTO):
    """A freshly minted session; the raw tokens exist only here and in the browser cookies."""

    principal: OperatorPrincipal
    session_token: str = Field(min_length=1, repr=False)
    csrf_token: str = Field(min_length=1, repr=False)


class OperatorSessionService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._repository = OperatorRepository(session)

    async def issue(self, operator_id: str) -> IssuedOperatorSession:
        """Mint a session for the allowlisted demo identity, or refuse value-free."""

        if not self._settings.operator_demo_enabled:
            raise OperatorSignInError("operator sign-in is disabled")
        if operator_id != DEMO_OPERATOR_ID:
            raise OperatorSignInError("operator identity is not allowed")
        session_token = _new_token()
        csrf_token = _new_token()
        now = _utcnow()
        record = OperatorSessionRecord(
            operator_id=operator_id,
            role=OPERATOR_ROLE,
            session_token_hash=_digest(session_token),
            csrf_secret_hash=_digest(csrf_token),
            expires_at=now + timedelta(seconds=self._settings.operator_session_ttl_seconds),
            created_at=now,
        )
        created = await self._repository.create_session(record)
        return IssuedOperatorSession(
            principal=OperatorPrincipal(
                session_id=created.id,
                operator_id=created.operator_id,
                role=created.role,
                expires_at=created.expires_at,
            ),
            session_token=session_token,
            csrf_token=csrf_token,
        )

    async def authenticate(self, session_token: str) -> OperatorPrincipal:
        """Resolve a raw session token to a principal, failing closed on any invalid state."""

        record = await self._repository.get_session_by_token_hash(_digest(session_token))
        if record is None or not self._is_active(record):
            raise OperatorAuthenticationError(
                "operator session authentication required"
            )
        if record.role != OPERATOR_ROLE:
            raise OperatorAuthorizationError("operator role is not authorized")
        return OperatorPrincipal(
            session_id=record.id,
            operator_id=record.operator_id,
            role=record.role,
            expires_at=record.expires_at,
        )

    async def revoke(self, session_token: str) -> None:
        """Revoke the server-side record behind a raw session token."""

        record = await self._repository.get_session_by_token_hash(_digest(session_token))
        if record is None:
            raise OperatorAuthenticationError(
                "operator session authentication required"
            )
        await self._repository.revoke_session(record.id, _utcnow())

    async def validate_csrf(
        self, principal: OperatorPrincipal, csrf_token: str
    ) -> bool:
        """Whether the presented CSRF token matches the session's stored secret.

        The record is re-read and re-checked (expiry, revocation, role) rather than trusted
        from the principal, and the hashes are compared in constant time. Any doubt answers
        False: validation fails closed.
        """

        record = await self._active_record(principal.session_id)
        if record is None or record.role != OPERATOR_ROLE:
            return False
        return hmac.compare_digest(_digest(csrf_token), record.csrf_secret_hash)

    def _is_active(self, record: OperatorSessionRecord) -> bool:
        return record.revoked_at is None and record.expires_at > _utcnow()

    async def _active_record(self, session_id: UUID) -> OperatorSessionRecord | None:
        """Re-read a session record by id; the repository looks tokens up only by hash."""

        try:
            row = await self._session.get(OperatorSessionRow, session_id)
        except SQLAlchemyError:
            await self._session.rollback()
            raise OperatorSessionError("operator session lookup failed") from None
        if row is None:
            return None
        record = OperatorSessionRecord.model_validate(row, from_attributes=True)
        return record if self._is_active(record) else None
