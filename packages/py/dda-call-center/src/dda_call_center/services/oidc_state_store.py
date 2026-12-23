"""The shared OIDC state store: atomic claim/finalize/release across workers.

Only the state hash and the claim token hash are persisted, never the raw values. `claim_valid`
atomically claims an unconsumed, unexpired, unclaimed (or expired-claim) row with a short claim
expiry in a single conditional UPDATE; the code exchange and ID-token validation then run outside
any database transaction. `finalize` conditionally consumes that exact claim and inserts the
verified identity in one transaction, so a stale or superseded claim cannot consume the row.
`release` clears the claim so provider or validation failures stay retryable, and claim expiry
recovers interrupted workers. One active (unconsumed) state is enforced per call by a partial
unique index. All failures are value-free.
"""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn, cast

from db import metadata
from db.models.dda_call_center import CallIdentity
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.models import OIDCStateClaim, OIDCStateRecord, VerifiedIdentity
from dda_call_center.security import OIDCCallback, OIDCError
from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

_CLAIM_TTL = timedelta(seconds=60)
_ACTIVE_STATE_INDEX = "uq_oidc_states_active_call"
# Postgres names the violated constraint in the error text; SQLAlchemy's adapted DBAPI errors do
# not proxy the constraint_name attribute, so the name is read from the message.
_UNIQUE_CONSTRAINT = re.compile(r'unique constraint "([^"]+)"')


class OIDCStateStoreError(RuntimeError):
    """The state store failed; the message deliberately contains no credential material."""


class OIDCStateExistsError(RuntimeError):
    """An active (unconsumed) state already exists for this call."""


class IdentityAlreadyVerifiedError(RuntimeError):
    """The call already has a verified identity; a new flow cannot replace it."""


def digest_state(state: str) -> str:
    """The only form of the state (or claim token) that is persisted or looked up."""

    return hashlib.sha256(state.encode("utf-8", "surrogatepass")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _reject_oidc_callback() -> NoReturn:
    raise OIDCError("OIDC callback validation failed") from None


class OIDCStateStore:
    """Persists authorization attempts and claims, finalizes, or releases them atomically."""

    def __init__(
        self, session: AsyncSession, *, claim_ttl: timedelta = _CLAIM_TTL
    ) -> None:
        self._session = session
        self._claim_ttl = claim_ttl

    async def create(self, record: OIDCStateRecord) -> None:
        """Insert a new state, first retiring this call's expired unconsumed states.

        The partial unique index on active states is the atomic guard: a concurrent create for the
        same call fails here rather than producing a second live link.
        """

        columns = metadata.tables["oidc_states"].c
        now = _now()
        try:
            # Autobegin shares one transaction for the retire and the insert; the partial unique
            # index stays the atomic guard against concurrent creates for the same call.
            await self._session.execute(
                update(OIDCStateRow)
                .where(columns.call_id == record.call_id)
                .where(columns.consumed_at.is_(None))
                .where(columns.expires_at <= now)
                .values(consumed_at=now)
            )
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
            await self._session.commit()
        except IntegrityError as error:
            await self._session.rollback()
            match = _UNIQUE_CONSTRAINT.search(str(error.orig))
            if match is not None and match.group(1) == _ACTIVE_STATE_INDEX:
                raise OIDCStateExistsError(
                    "an active OIDC state already exists for this call"
                ) from None
            raise OIDCStateStoreError("OIDC state storage failed") from None
        except SQLAlchemyError:
            await self._session.rollback()
            raise OIDCStateStoreError("OIDC state storage failed") from None

    async def claim_valid(self, callback: OIDCCallback) -> OIDCStateClaim:
        """Atomically claim the callback's state row and return its stored material.

        One conditional UPDATE does the lookup and the claim: the row must exist, be unconsumed,
        unexpired, and unclaimed (or hold an expired claim, which recovers interrupted workers).
        Concurrent claimers race on the row lock and exactly one matches. The raw claim token is
        returned once; only its hash is persisted.
        """

        columns = metadata.tables["oidc_states"].c
        now = _now()
        claim_token = secrets.token_urlsafe(32)
        try:
            result = cast(
                CursorResult[Any],
                await self._session.execute(
                    update(OIDCStateRow)
                    .where(columns.state_hash == digest_state(callback.state))
                    .where(columns.consumed_at.is_(None))
                    .where(columns.expires_at > now)
                    .where(
                        or_(
                            columns.claim_expires_at.is_(None),
                            columns.claim_expires_at <= now,
                        )
                    )
                    .values(
                        claim_token_hash=digest_state(claim_token),
                        claim_expires_at=now + self._claim_ttl,
                    )
                    .returning(
                        columns.call_id,
                        columns.nonce,
                        columns.code_verifier,
                        columns.redirect_uri,
                        columns.expires_at,
                    )
                ),
            )
            row: Any = result.first()
            if row is None:
                await self._session.rollback()
                _reject_oidc_callback()
            call_id, nonce, code_verifier, redirect_uri, expires_at = row
            if expires_at.tzinfo is None:
                await self._session.rollback()
                _reject_oidc_callback()
            await self._session.commit()
        except OIDCError:
            await self._session.rollback()
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise OIDCStateStoreError("OIDC state storage failed") from None
        return OIDCStateClaim(
            claim_token=claim_token,
            call_id=call_id,
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
        )

    async def finalize(
        self, claim: OIDCStateClaim, identity: VerifiedIdentity
    ) -> VerifiedIdentity:
        """Consume the claim and insert the identity in one transaction.

        The conditional UPDATE matches only this exact, unexpired, unconsumed claim, so a stale
        worker whose claim was superseded or released cannot consume the row. An existing verified
        identity is never replaced: the whole transaction rolls back instead.
        """

        columns = metadata.tables["oidc_states"].c
        identity_columns = metadata.tables["call_identities"].c
        now = _now()
        try:
            # Autobegin shares one transaction for the consume, the identity check, and the
            # insert; every failure path rolls back, so consumption and identity stay atomic.
            result = cast(
                CursorResult[Any],
                await self._session.execute(
                    update(OIDCStateRow)
                    .where(columns.claim_token_hash == digest_state(claim.claim_token))
                    .where(columns.consumed_at.is_(None))
                    .where(columns.claim_expires_at > now)
                    .values(
                        consumed_at=now, claim_token_hash=None, claim_expires_at=None
                    )
                    .returning(columns.call_id)
                ),
            )
            row = result.first()
            if row is None or row[0] != claim.call_id:
                await self._session.rollback()
                _reject_oidc_callback()
            call_id = row[0]
            existing = await self._session.execute(
                select(CallIdentity).where(identity_columns.call_id == call_id)
            )
            if existing.scalar_one_or_none() is not None:
                await self._session.rollback()
                raise IdentityAlreadyVerifiedError(
                    "the call already has a verified identity"
                )
            self._session.add(
                CallIdentity(
                    call_id=call_id,
                    subject=identity.subject,
                    full_name=identity.full_name,
                    email=identity.email,
                    phone_number=identity.phone_number,
                    authenticated_at=now,
                )
            )
            await self._session.commit()
        except (OIDCError, IdentityAlreadyVerifiedError):
            await self._session.rollback()
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise OIDCStateStoreError("OIDC state storage failed") from None
        return identity.model_copy(update={"authenticated_at": now})

    async def release(self, claim: OIDCStateClaim) -> None:
        """Clear this exact claim so the callback can be retried; idempotent and stale-safe."""

        columns = metadata.tables["oidc_states"].c
        try:
            await self._session.execute(
                update(OIDCStateRow)
                .where(columns.claim_token_hash == digest_state(claim.claim_token))
                .where(columns.consumed_at.is_(None))
                .values(claim_token_hash=None, claim_expires_at=None)
            )
            await self._session.commit()
        except SQLAlchemyError:
            await self._session.rollback()
            raise OIDCStateStoreError("OIDC state storage failed") from None
