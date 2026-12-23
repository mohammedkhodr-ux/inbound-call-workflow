from dataclasses import dataclass
from datetime import datetime
from typing import Sequence
from uuid import UUID

from db import metadata
from db.models.dda_call_center import (
    Call,
    Notification,
    SurveyResponse as SurveyResponseRow,
    TicketAction,
    WrapupOutbox,
)
from db.models.operator_audit_event import (
    OperatorAuditEvent as OperatorAuditEventRow,
)
from db.models.operator_session import OperatorSession as OperatorSessionRow
from dda_call_center.models import CallRecord, NotificationRecord, WrapupResult
from dda_call_center.operator.models import OperatorAuditEvent, OperatorSessionRecord
from dda_call_center.services.notifications import SurveyResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession


class OperatorRepositoryError(RuntimeError):
    """An operator persistence failure with a deliberately value-free message."""


@dataclass(frozen=True)
class OperatorTicketIntentRead:
    """The non-sensitive intent fields needed to compute operator review state."""

    ticket_id: str
    action_type: str
    status: str


@dataclass(frozen=True)
class OperatorCallRead:
    """Internal persistence read; never a public operator API response."""

    call: CallRecord
    outbox_state: str
    wrapup: WrapupResult | None
    ticket_intents: tuple[OperatorTicketIntentRead, ...]
    notifications: tuple[NotificationRecord, ...]
    survey: SurveyResponse | None


def _session_record(row: OperatorSessionRow) -> OperatorSessionRecord:
    return OperatorSessionRecord.model_validate(row, from_attributes=True)


def _audit_event(row: OperatorAuditEventRow) -> OperatorAuditEvent:
    return OperatorAuditEvent.model_validate(row, from_attributes=True)


def _wrapup_result(
    call_id: UUID,
    outbox: WrapupOutbox,
    ticket_rows: Sequence[TicketAction],
) -> WrapupResult | None:
    """Prefer the outbox result, with the transactional wrap-up intent as fallback."""

    candidates = [outbox.result]
    candidates.extend(
        row.result
        for row in ticket_rows
        if row.idempotency_key == f"wrapup:{call_id}"
    )
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            return WrapupResult.model_validate(candidate)
        except ValidationError:
            continue
    return None


class OperatorRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_call_reads(
        self,
        *,
        language: str | None,
        disposition: str | None,
        limit: int,
        offset: int = 0,
    ) -> list[OperatorCallRead]:
        """Read one bounded newest-first page; review state is computed by the service."""

        call_columns = metadata.tables["calls"].c
        outbox_columns = metadata.tables["wrapup_outbox"].c
        statement = (
            select(Call, WrapupOutbox)
            .join(WrapupOutbox, outbox_columns.call_id == call_columns.id)
            .order_by(call_columns.created_at.desc(), call_columns.id)
            .limit(limit)
            .offset(offset)
        )
        if language is not None:
            statement = statement.where(call_columns.language == language)
        if disposition is not None:
            statement = statement.where(call_columns.disposition == disposition)
        try:
            result = await self._session.execute(statement)
            rows = [(call, outbox) for call, outbox in result.all()]
            return await self._hydrate_call_reads(rows)
        except (SQLAlchemyError, ValidationError):
            await self._session.rollback()
            raise OperatorRepositoryError("operator call read failed") from None

    async def get_call_read(self, call_id: UUID) -> OperatorCallRead | None:
        """Read a call only when it belongs to the wrap-up outbox queue."""

        call_columns = metadata.tables["calls"].c
        outbox_columns = metadata.tables["wrapup_outbox"].c
        try:
            result = await self._session.execute(
                select(Call, WrapupOutbox)
                .join(WrapupOutbox, outbox_columns.call_id == call_columns.id)
                .where(call_columns.id == call_id)
            )
            rows = [(call, outbox) for call, outbox in result.all()]
            reads = await self._hydrate_call_reads(rows)
            return reads[0] if reads else None
        except (SQLAlchemyError, ValidationError):
            await self._session.rollback()
            raise OperatorRepositoryError("operator call read failed") from None

    async def _hydrate_call_reads(
        self, rows: Sequence[tuple[Call, WrapupOutbox]]
    ) -> list[OperatorCallRead]:
        """Hydrate at most three batched secondary reads, never per-row queries."""

        if not rows:
            return []
        call_ids = [call.id for call, _ in rows]
        ticket_columns = metadata.tables["ticket_actions"].c
        notification_columns = metadata.tables["notifications"].c
        survey_columns = metadata.tables["survey_responses"].c
        ticket_result = await self._session.execute(
            select(TicketAction)
            .where(ticket_columns.call_id.in_(call_ids))
            .order_by(ticket_columns.created_at, ticket_columns.id)
        )
        notification_result = await self._session.execute(
            select(Notification)
            .where(notification_columns.call_id.in_(call_ids))
            .order_by(notification_columns.created_at, notification_columns.id)
        )
        survey_result = await self._session.execute(
            select(SurveyResponseRow).where(survey_columns.call_id.in_(call_ids))
        )
        tickets_by_call: dict[UUID, list[TicketAction]] = {}
        for ticket_row in ticket_result.scalars().all():
            tickets_by_call.setdefault(ticket_row.call_id, []).append(ticket_row)
        notifications_by_call: dict[UUID, list[Notification]] = {}
        for notification_row in notification_result.scalars().all():
            notifications_by_call.setdefault(notification_row.call_id, []).append(
                notification_row
            )
        surveys_by_call = {
            survey_row.call_id: survey_row
            for survey_row in survey_result.scalars().all()
        }

        reads: list[OperatorCallRead] = []
        for call, outbox in rows:
            ticket_rows = tickets_by_call.get(call.id, [])
            wrapup = _wrapup_result(call.id, outbox, ticket_rows)
            survey_row = surveys_by_call.get(call.id)
            reads.append(
                OperatorCallRead(
                    call=CallRecord.model_validate(call, from_attributes=True),
                    outbox_state=outbox.state,
                    wrapup=wrapup,
                    ticket_intents=tuple(
                        OperatorTicketIntentRead(
                            ticket_id=row.ticket_id,
                            action_type=row.action_type,
                            status=row.status,
                        )
                        for row in ticket_rows
                    ),
                    notifications=tuple(
                        NotificationRecord.model_validate(row, from_attributes=True)
                        for row in notifications_by_call.get(call.id, [])
                    ),
                    survey=(
                        SurveyResponse.model_validate(survey_row, from_attributes=True)
                        if survey_row is not None
                        else None
                    ),
                )
            )
        return reads

    async def create_session(
        self, record: OperatorSessionRecord
    ) -> OperatorSessionRecord:
        try:
            row = OperatorSessionRow(**record.model_dump())
            self._session.add(row)
            await self._session.commit()
            await self._session.refresh(row)
            return _session_record(row)
        except (SQLAlchemyError, ValidationError):
            await self._session.rollback()
            raise OperatorRepositoryError("operator session storage failed") from None

    async def get_session_by_token_hash(
        self, token_hash: str
    ) -> OperatorSessionRecord | None:
        columns = metadata.tables["operator_sessions"].c
        try:
            result = await self._session.execute(
                select(OperatorSessionRow).where(
                    columns.session_token_hash == token_hash
                )
            )
            row = result.scalar_one_or_none()
            return _session_record(row) if row is not None else None
        except (SQLAlchemyError, ValidationError):
            await self._session.rollback()
            raise OperatorRepositoryError("operator session lookup failed") from None

    async def revoke_session(self, session_id: UUID, revoked_at: datetime) -> None:
        try:
            row = await self._session.get(OperatorSessionRow, session_id)
            if row is None:
                await self._session.rollback()
                raise OperatorRepositoryError("operator session not found")
            row.revoked_at = revoked_at
            await self._session.commit()
        except OperatorRepositoryError:
            raise
        except SQLAlchemyError:
            await self._session.rollback()
            raise OperatorRepositoryError("operator session revocation failed") from None

    async def append_audit(self, event: OperatorAuditEvent) -> OperatorAuditEvent:
        try:
            row = OperatorAuditEventRow(**event.model_dump())
            self._session.add(row)
            await self._session.commit()
            await self._session.refresh(row)
            return _audit_event(row)
        except (SQLAlchemyError, ValidationError):
            await self._session.rollback()
            raise OperatorRepositoryError("operator audit storage failed") from None

    async def list_audit_events(self, call_id: UUID) -> list[OperatorAuditEvent]:
        columns = metadata.tables["operator_audit_events"].c
        try:
            result = await self._session.execute(
                select(OperatorAuditEventRow)
                .where(columns.call_id == call_id)
                .order_by(columns.created_at, columns.id)
            )
            return [_audit_event(row) for row in result.scalars().all()]
        except (SQLAlchemyError, ValidationError):
            await self._session.rollback()
            raise OperatorRepositoryError("operator audit lookup failed") from None
