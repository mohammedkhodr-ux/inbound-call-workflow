"""Call intake service (plan task 5): `start_call(event) -> CallRecord`.

A retried Genesys webhook returns the existing call for the conversation instead of failing on the
unique constraint or duplicating the record; the first write wins.
"""

from db import metadata
from db.models.dda_call_center import Call
from dda_call_center.adapters.genesys import GenesysCallEvent
from dda_call_center.models import CallCreate, CallRecord
from dda_call_center.repositories import CallRepository
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class CallService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._calls = CallRepository(session)

    async def start_call(self, event: GenesysCallEvent) -> CallRecord:
        # Column expressions come from the metadata table, not the model class: without the
        # SQLAlchemy mypy plugin a model attribute compares as its Python type, not a column.
        columns = metadata.tables["calls"].c
        result = await self._session.execute(
            select(Call).where(columns.genesys_conversation_id == event.conversation_id)
        )
        existing: Call | None = result.scalar_one_or_none()
        if existing is not None:
            # A retried webhook: the call already exists, so return it unchanged.
            return CallRecord.model_validate(existing, from_attributes=True)
        return await self._calls.create(
            CallCreate(
                genesys_conversation_id=event.conversation_id,
                language=event.language,
            )
        )
