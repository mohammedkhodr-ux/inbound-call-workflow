"""The shared OIDC state store: distributed, single-use callback consumption (plan task 5).

Unlike the Task 3 in-process `OIDCState` guard, consumption lives in the shared Postgres row, so
replay protection holds across workers. Only the state's SHA-256 hash is persisted. `consume_valid`
validates state, nonce, PKCE verifier, absolute redirect URI and expiry against that row, then
atomically marks it consumed with a conditional UPDATE guarded by `consumed_at IS NULL`: two
independent store/session instances racing the same valid callback allow exactly one success, and
invalid callbacks never consume the row. All failures are value-free.
"""

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Any, NoReturn, cast
from uuid import UUID

from db import metadata
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.models import DTO
from dda_call_center.security import OIDCCallback, OIDCError
from env.dda_call_center import require_absolute_uri
from pydantic import Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession


class OIDCStateStoreError(RuntimeError):
    """The state store failed; the message deliberately contains no credential material."""


def digest_state(state: str) -> str:
    """The only form of the state that is persisted or looked up."""

    return hashlib.sha256(state.encode("utf-8", "surrogatepass")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _secure_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(
        left.encode("utf-8", "surrogatepass"),
        right.encode("utf-8", "surrogatepass"),
    )


def _is_absolute_uri(value: str) -> bool:
    try:
        require_absolute_uri(value)
    except ValueError:
        return False
    return True


def _reject_oidc_callback() -> NoReturn:
    raise OIDCError("OIDC callback validation failed") from None


class OIDCStateRecord(DTO):
    """The persisted form of one authorization attempt (spec section 4 data model)."""

    call_id: UUID
    state_hash: str = Field(pattern="^[0-9a-f]{64}$", repr=False)
    nonce: str = Field(min_length=1, repr=False)
    code_verifier: str = Field(min_length=43, max_length=128, repr=False)
    redirect_uri: str = Field(min_length=1)
    expires_at: datetime
    consumed_at: datetime | None = None

    @field_validator("redirect_uri")
    @classmethod
    def _redirect_uri_is_absolute(cls, value: str) -> str:
        return require_absolute_uri(value)

    @field_validator("expires_at")
    @classmethod
    def _expiry_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        return value


class OIDCStateStore:
    """Persists authorization attempts and consumes them atomically across workers."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, record: OIDCStateRecord) -> None:
        self._session.add(
            OIDCStateRow(
                call_id=record.call_id,
                state_hash=record.state_hash,
                nonce=record.nonce,
                code_verifier=record.code_verifier,
                redirect_uri=record.redirect_uri,
                expires_at=record.expires_at,
            )
        )
        try:
            await self._session.commit()
        except SQLAlchemyError:
            await self._session.rollback()
            raise OIDCStateStoreError("OIDC state storage failed") from None

    async def consume_valid(self, callback: OIDCCallback) -> OIDCStateRecord:
        """Validate the callback against the shared row, then atomically consume it.

        The conditional UPDATE re-checks the unconsumed, unexpired row while holding the row lock,
        so a concurrent valid callback that validated against the same pre-consumption read still
        fails here: exactly one success. Any validation failure raises before the UPDATE, leaving
        the row unconsumed. All failures are value-free.
        """

        now = _now()
        # Column expressions come from the metadata table, not the model class: without the
        # SQLAlchemy mypy plugin a model attribute compares as its Python type, not a column.
        columns = metadata.tables["oidc_states"].c
        try:
            result = await self._session.execute(
                select(OIDCStateRow).where(
                    columns.state_hash == digest_state(callback.state)
                )
            )
            row: OIDCStateRow | None = result.scalar_one_or_none()
            record = self._validate(callback, row, now)
            assert (
                row is not None
            )  # `_validate` rejects a missing row; this narrows the type
            consumed = cast(
                CursorResult[Any],
                await self._session.execute(
                    update(OIDCStateRow)
                    .where(columns.id == row.id)
                    .where(columns.consumed_at.is_(None))
                    .where(columns.expires_at > now)
                    .values(consumed_at=now)
                ),
            )
            if consumed.rowcount != 1:
                await self._session.rollback()
                _reject_oidc_callback()
            await self._session.commit()
        except OIDCError:
            await self._session.rollback()
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise OIDCStateStoreError("OIDC state storage failed") from None
        return record.model_copy(update={"consumed_at": now})

    def _validate(
        self, callback: OIDCCallback, row: OIDCStateRow | None, now: datetime
    ) -> OIDCStateRecord:
        if row is None or row.consumed_at is not None:
            _reject_oidc_callback()
        if row.expires_at.tzinfo is None or now >= row.expires_at.astimezone(UTC):
            _reject_oidc_callback()
        checks = (
            _secure_equal(callback.nonce, row.nonce),
            _secure_equal(callback.code_verifier, row.code_verifier),
            _secure_equal(callback.redirect_uri, row.redirect_uri),
            _is_absolute_uri(row.redirect_uri),
        )
        if not all(checks):
            _reject_oidc_callback()
        return OIDCStateRecord(
            call_id=row.call_id,
            state_hash=row.state_hash,
            nonce=row.nonce,
            code_verifier=row.code_verifier,
            redirect_uri=row.redirect_uri,
            expires_at=row.expires_at,
            consumed_at=row.consumed_at,
        )
