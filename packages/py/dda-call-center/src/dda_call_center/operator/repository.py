from datetime import datetime
from uuid import UUID

from db import metadata
from db.models.operator_audit_event import (
    OperatorAuditEvent as OperatorAuditEventRow,
)
from db.models.operator_session import OperatorSession as OperatorSessionRow
from dda_call_center.operator.models import OperatorAuditEvent, OperatorSessionRecord
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession


class OperatorRepositoryError(RuntimeError):
    """An operator persistence failure with a deliberately value-free message."""


def _session_record(row: OperatorSessionRow) -> OperatorSessionRecord:
    return OperatorSessionRecord.model_validate(row, from_attributes=True)


def _audit_event(row: OperatorAuditEventRow) -> OperatorAuditEvent:
    return OperatorAuditEvent.model_validate(row, from_attributes=True)


class OperatorRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
