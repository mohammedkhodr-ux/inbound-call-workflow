"""Call intake service (plan task 5): `start_call(event) -> CallRecord`.

The create is a race-safe get-or-create: an INSERT ... ON CONFLICT DO NOTHING keyed on the Genesys
conversation ID, so concurrent retries of the same signed event cannot duplicate the call or fail
on the unique constraint; the loser reads back the winner's row. The first write wins.
"""

from typing import Any, cast
from uuid import uuid4

from db import metadata
from db.models.dda_call_center import Call
from dda_call_center.adapters.genesys import GenesysCallEvent
from dda_call_center.models import CallRecord
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession


class CallService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def start_call(self, event: GenesysCallEvent) -> CallRecord:
        # Column expressions come from the metadata table, not the model class: without the
        # SQLAlchemy mypy plugin a model attribute compares as its Python type, not a column.
        columns = metadata.tables["calls"].c
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                insert(Call)
                .values(
                    # Core inserts do not apply the model's Python-side defaults, so the id and
                    # state are provided explicitly; timestamps keep their server defaults.
                    id=uuid4(),
                    genesys_conversation_id=event.conversation_id,
                    language=event.language,
                    state="inbound",
                )
                .on_conflict_do_nothing(index_elements=["genesys_conversation_id"])
                .returning(columns.id)
            ),
        )
        inserted = result.first()
        await self._session.commit()
        if inserted is not None:
            created = await self._session.get(Call, inserted[0])
            if created is not None:
                return CallRecord.model_validate(created, from_attributes=True)
        # A concurrent or earlier delivery already created this call: return that row.
        existing_result = await self._session.execute(
            select(Call).where(columns.genesys_conversation_id == event.conversation_id)
        )
        existing: Call | None = existing_result.scalar_one_or_none()
        if existing is None:
            # Unreachable: the insert either succeeded or conflicted with an existing row.
            raise RuntimeError("call intake lost the race without a stored call")
        return CallRecord.model_validate(existing, from_attributes=True)
