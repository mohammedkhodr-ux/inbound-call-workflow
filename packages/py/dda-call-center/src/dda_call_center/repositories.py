from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from db import metadata
from db.models.dda_call_center import Call, CallIdentity, TicketAction, WebhookEvent
from dda_call_center.models import (
    CallCreate,
    CallRecord,
    ConsentEvidence,
    VerifiedIdentity,
    WebhookEventCreate,
    WrapupResult,
)
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession


def _wrapup_idempotency_key(call_id: UUID) -> str:
    return f"wrapup:{call_id}"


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

    async def get_by_mistral_session_id(self, session_id: str) -> CallRecord | None:
        columns = metadata.tables["calls"].c
        result = await self._session.execute(
            select(Call).where(columns.mistral_session_id == session_id)
        )
        row = result.scalar_one_or_none()
        return _call_record(row) if row is not None else None

    async def get_identity(self, call_id: UUID) -> VerifiedIdentity | None:
        columns = metadata.tables["call_identities"].c
        result = await self._session.execute(
            select(CallIdentity).where(columns.call_id == call_id)
        )
        row = result.scalar_one_or_none()
        return (
            VerifiedIdentity.model_validate(row, from_attributes=True)
            if row is not None
            else None
        )

    async def get_wrapup_result(self, call_id: UUID) -> WrapupResult | None:
        columns = metadata.tables["ticket_actions"].c
        result = await self._session.execute(
            select(TicketAction).where(
                columns.idempotency_key == _wrapup_idempotency_key(call_id)
            )
        )
        row = result.scalar_one_or_none()
        if row is None or row.result is None:
            return None
        return WrapupResult.model_validate(row.result)

    async def complete_wrapup(
        self,
        call_id: UUID,
        result: WrapupResult,
        evidence: ConsentEvidence | None,
    ) -> WrapupResult:
        """Persist the final Genesys disposition and idempotency record in one transaction."""

        row = await self._session.get(Call, call_id)
        if row is None:
            raise LookupError("call not found")
        statement = (
            insert(TicketAction)
            .values(
                id=uuid4(),
                call_id=call_id,
                ticket_id=result.ticket_id or "none",
                action_type=result.ticket_action or "wrapup",
                reason=result.reason,
                consent_evidence=(
                    evidence.model_dump(mode="json") if evidence is not None else None
                ),
                result=result.model_dump(mode="json"),
                idempotency_key=_wrapup_idempotency_key(call_id),
            )
            .on_conflict_do_nothing()
        )
        inserted = cast(
            CursorResult[Any], await self._session.execute(statement)
        )
        if inserted.rowcount == 0:
            await self._session.rollback()
            existing = await self.get_wrapup_result(call_id)
            if existing is None:
                raise RuntimeError("wrap-up idempotency record is incomplete")
            return existing
        now = datetime.now(UTC)
        row.state = "ended"
        row.disposition = result.disposition
        row.ended_at = now
        row.updated_at = now
        await self._session.commit()
        return result

    async def release_webhook(self, *, provider: str, session_id: str, event: str) -> None:
        """Release a dedup claim when enqueue failed, allowing the provider retry to recover."""

        columns = metadata.tables["webhook_events"].c
        await self._session.execute(
            delete(WebhookEvent).where(
                columns.provider == provider,
                columns.session_id == session_id,
                columns.event == event,
            )
        )
        await self._session.commit()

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
