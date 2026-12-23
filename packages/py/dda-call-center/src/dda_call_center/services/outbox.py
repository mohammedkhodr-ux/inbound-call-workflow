"""Transactional webhook outbox with expiring, hashed leases (Task 9 recovery)."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from db import metadata
from db.models.dda_call_center import Call, WebhookEvent, WrapupOutbox
from dda_call_center.models import (
    WebhookEventCreate,
    WrapupOutboxClaim,
    WrapupResult,
)
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Any, cast

_FAILURE_REASON = "wrap-up delivery failed; review required"


class StaleClaimError(RuntimeError):
    """The lease was expired, released, completed, or replaced by another worker."""


class OutboxStateError(RuntimeError):
    """The outbox row is not in a state that permits the requested transition."""


def _lease_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(UTC)


class WrapupOutboxRepository:
    def __init__(
        self,
        session: AsyncSession,
        *,
        lease_duration: timedelta = timedelta(seconds=30),
        max_attempts: int = 3,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if lease_duration <= timedelta(0) or max_attempts < 1:
            raise ValueError("invalid outbox lease configuration")
        self._session = session
        self._lease_duration = lease_duration
        self._max_attempts = max_attempts
        self._clock = clock or _utcnow

    async def enqueue_webhook(self, event: WebhookEventCreate, call_id: UUID) -> bool:
        """Commit the provider dedup record and its outbox row in one transaction."""

        if event.session_id is None:
            raise ValueError("wrap-up outbox requires a Mistral session_id")
        try:
            webhook = cast(
                CursorResult[Any],
                await self._session.execute(
                    insert(WebhookEvent)
                    .values(id=uuid4(), **event.model_dump())
                    .on_conflict_do_nothing()
                ),
            )
            if webhook.rowcount != 1:
                await self._session.commit()
                return False
            await self._session.execute(
                insert(WrapupOutbox).values(
                    id=uuid4(),
                    call_id=call_id,
                    session_id=event.session_id,
                    event=event.event,
                    payload_hash=event.payload_hash,
                    execution_id=f"dda-wrapup-{call_id}",
                    state="pending",
                    attempts=0,
                )
            )
            await self._session.commit()
            return True
        except Exception:
            await self._session.rollback()
            raise

    async def claim_next(self, now: datetime) -> WrapupOutboxClaim | None:
        """Atomically claim one pending row or one started row with an expired lease."""

        if now.tzinfo is None:
            raise ValueError("claim time must be timezone-aware")
        columns = metadata.tables["wrapup_outbox"].c
        result = await self._session.execute(
            select(WrapupOutbox)
            .where(
                or_(
                    and_(
                        columns.state == "pending",
                        or_(
                            columns.lease_expires_at.is_(None),
                            columns.lease_expires_at <= now,
                        ),
                    ),
                    and_(
                        columns.state == "started",
                        columns.lease_expires_at <= now,
                    ),
                )
            )
            .order_by(columns.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        row = result.scalar_one_or_none()
        if row is None:
            await self._session.commit()
            return None
        token = uuid4().hex
        row.lease_token_hash = _lease_hash(token)
        row.lease_expires_at = now + self._lease_duration
        row.attempts += 1
        row.updated_at = now
        await self._session.commit()
        return WrapupOutboxClaim(
            id=row.id,
            call_id=row.call_id,
            session_id=row.session_id,
            event=row.event,
            payload_hash=row.payload_hash,
            execution_id=row.execution_id,
            state=row.state,
            lease_token=token,
            lease_expires_at=row.lease_expires_at,
            attempts=row.attempts,
            result=(
                WrapupResult.model_validate(row.result)
                if row.result is not None
                else None
            ),
        )

    async def mark_started(
        self, claim: WrapupOutboxClaim, execution_id: str
    ) -> None:
        if execution_id != claim.execution_id:
            raise ValueError("execution ID does not match the outbox claim")
        columns = metadata.tables["wrapup_outbox"].c
        now = self._clock()
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                update(WrapupOutbox)
                .where(
                    columns.id == claim.id,
                    columns.lease_token_hash == _lease_hash(claim.lease_token),
                    columns.lease_expires_at > now,
                )
                .values(
                    state="started",
                    execution_id=execution_id,
                    started_at=now,
                    updated_at=now,
                )
            ),
        )
        if result.rowcount != 1:
            await self._session.rollback()
            raise StaleClaimError("outbox lease is stale")
        await self._session.commit()

    async def save_result(
        self, claim: WrapupOutboxClaim, result: WrapupResult
    ) -> None:
        if result.call_id != claim.call_id:
            raise ValueError("result does not match the outbox claim")
        columns = metadata.tables["wrapup_outbox"].c
        now = self._clock()
        updated = cast(
            CursorResult[Any],
            await self._session.execute(
                update(WrapupOutbox)
                .where(
                    columns.id == claim.id,
                    columns.lease_token_hash == _lease_hash(claim.lease_token),
                    columns.lease_expires_at > now,
                )
                .values(result=result.model_dump(mode="json"), updated_at=now)
            ),
        )
        if updated.rowcount != 1:
            await self._session.rollback()
            raise StaleClaimError("outbox lease is stale")
        await self._session.commit()

    async def complete(self, claim: WrapupOutboxClaim) -> None:
        columns = metadata.tables["wrapup_outbox"].c
        now = self._clock()
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                update(WrapupOutbox)
                .where(
                    columns.id == claim.id,
                    columns.lease_token_hash == _lease_hash(claim.lease_token),
                    columns.lease_expires_at > now,
                    columns.state == "started",
                    columns.result.is_not(None),
                )
                .values(
                    state="completed",
                    lease_token_hash=None,
                    lease_expires_at=None,
                    completed_at=now,
                    updated_at=now,
                )
            ),
        )
        if result.rowcount != 1:
            await self._session.rollback()
            raise StaleClaimError("outbox lease is stale or result is incomplete")
        await self._session.commit()

    async def release(self, claim: WrapupOutboxClaim, retryable: bool) -> None:
        """Release a lease, or move a bounded/permanent failure to value-free review."""

        failed = not retryable or claim.attempts >= self._max_attempts
        columns = metadata.tables["wrapup_outbox"].c
        now = self._clock()
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                update(WrapupOutbox)
                .where(
                    columns.id == claim.id,
                    columns.lease_token_hash == _lease_hash(claim.lease_token),
                )
                .values(
                    state="failed" if failed else "pending",
                    lease_token_hash=None,
                    lease_expires_at=None,
                    failure_reason=_FAILURE_REASON if failed else None,
                    updated_at=now,
                )
            ),
        )
        if result.rowcount != 1:
            await self._session.rollback()
            raise StaleClaimError("outbox lease is stale")
        if failed:
            call = await self._session.get(Call, claim.call_id)
            if call is not None:
                call.disposition = "review_required"
                call.updated_at = now
        await self._session.commit()
