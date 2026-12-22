from typing import Any, cast
from uuid import UUID, uuid4

from db.models.dda_call_center import Call, WebhookEvent
from dda_call_center.models import CallCreate, CallRecord, WebhookEventCreate
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession


def _call_record(row: Call) -> CallRecord:
    return CallRecord(
        id=row.id,
        genesys_conversation_id=row.genesys_conversation_id,
        mistral_session_id=row.mistral_session_id,
        language=row.language,
        state=row.state,
        disposition=row.disposition,
        created_at=row.created_at,
        updated_at=row.updated_at,
        ended_at=row.ended_at,
    )


class CallRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, call: CallCreate) -> CallRecord:
        row = Call(
            genesys_conversation_id=call.genesys_conversation_id,
            mistral_session_id=call.mistral_session_id,
            language=call.language,
            state=call.state,
            disposition=call.disposition,
        )
        self._session.add(row)
        await self._session.commit()
        await self._session.refresh(row)
        return _call_record(row)

    async def get(self, call_id: UUID) -> CallRecord | None:
        row = await self._session.get(Call, call_id)
        return _call_record(row) if row is not None else None

    async def record_webhook(self, event: WebhookEventCreate) -> bool:
        statement = (
            insert(WebhookEvent)
            .values(id=uuid4(), **event.model_dump())
            .on_conflict_do_nothing()
        )
        result = cast(
            CursorResult[Any],
            await self._session.execute(statement),
        )
        await self._session.commit()
        return result.rowcount == 1
