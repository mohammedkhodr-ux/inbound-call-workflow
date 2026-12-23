"""Call intake service (plan task 5): `start_call(event) -> CallRecord`.

The create is a race-safe get-or-create: an INSERT ... ON CONFLICT DO NOTHING keyed on the Genesys
conversation ID, so concurrent retries of the same signed event cannot duplicate the call or fail
on the unique constraint; the loser reads back the winner's row. The first write wins.
"""

from typing import Any, cast
from uuid import UUID, uuid4

from db import metadata
from db.models.dda_call_center import Call
from dda_call_center.adapters.genesys import GenesysCallEvent
from dda_call_center.models import CallRecord, WebhookEventCreate
from dda_call_center.repositories import CallRepository
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession


class CallService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def start_call(self, event: GenesysCallEvent) -> CallRecord:
        inserted_id = await self._insert_call(event)
        await self._session.commit()
        return await self._read_call(event, inserted_id)

    async def start_call_with_webhook(
        self, event: GenesysCallEvent, webhook: WebhookEventCreate
    ) -> tuple[CallRecord, bool]:
        """Commit the race-safe call get-or-create and provider/event dedup together."""

        inserted_id = await self._insert_call(event)
        call = await self._read_call(event, inserted_id)
        repository = CallRepository(self._session)
        first_delivery = await repository.record_webhook_in_transaction(webhook)
        await self._session.commit()
        return call, first_delivery

    async def _insert_call(self, event: GenesysCallEvent) -> UUID | None:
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
        return cast(UUID, inserted[0]) if inserted is not None else None

    async def _read_call(
        self, event: GenesysCallEvent, inserted_id: UUID | None
    ) -> CallRecord:
        if inserted_id is not None:
            created = await self._session.get(Call, inserted_id)
            if created is not None:
                return CallRecord.model_validate(created, from_attributes=True)
        # A concurrent or earlier delivery already created this call: return that row.
        columns = metadata.tables["calls"].c
        existing_result = await self._session.execute(
            select(Call).where(columns.genesys_conversation_id == event.conversation_id)
        )
        existing: Call | None = existing_result.scalar_one_or_none()
        if existing is None:
            # Unreachable: the insert either succeeded or conflicted with an existing row.
            raise RuntimeError("call intake lost the race without a stored call")
        return CallRecord.model_validate(existing, from_attributes=True)
