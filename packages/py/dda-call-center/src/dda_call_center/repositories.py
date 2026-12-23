from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from db import metadata
from db.models.dda_call_center import (
    Call,
    CallIdentity,
    Notification,
    TicketAction,
    WebhookEvent,
)
from dda_call_center.models import (
    CallCreate,
    CallRecord,
    ConsentEvidence,
    DeliveryResult,
    NotificationRecord,
    Ticket,
    TicketIntent,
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


def _genesys_notification_key(call_id: UUID) -> str:
    return f"genesys-disposition:{call_id}"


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


def _notification_record(row: Notification) -> NotificationRecord:
    return NotificationRecord(
        call_id=row.call_id,
        channel=row.channel,
        template_version=row.template_version,
        idempotency_key=row.idempotency_key,
        delivery_state=row.delivery_state,
        provider_reference=row.provider_reference,
        created_at=row.created_at,
        updated_at=row.updated_at,
        delivered_at=row.delivered_at,
    )


def _ticket_intent(row: TicketAction) -> TicketIntent:
    if row.expected_state is None:
        raise ValueError("ticket intent baseline is missing")
    return TicketIntent(
        idempotency_key=row.idempotency_key,
        call_id=row.call_id,
        ticket_id=row.ticket_id,
        action_type=row.action_type,
        expected_state=row.expected_state,
        expected_work_notes=row.expected_work_notes,
        status=row.status,
        reason=row.reason,
        consent_evidence=(
            ConsentEvidence.model_validate(row.consent_evidence)
            if row.consent_evidence is not None
            else None
        ),
        result=row.result,
        provider_reference=row.provider_reference,
        attempts=row.attempts,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_attempt_at=row.last_attempt_at,
        completed_at=row.completed_at,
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
        """Commit final result, call disposition, and pending Genesys delivery together."""

        row = await self._session.get(Call, call_id)
        if row is None:
            raise LookupError("call not found")
        columns = metadata.tables["ticket_actions"].c
        existing_result = await self._session.execute(
            select(TicketAction).where(
                columns.idempotency_key == _wrapup_idempotency_key(call_id)
            )
        )
        existing = existing_result.scalar_one_or_none()
        existing_wrapup = (
            WrapupResult.model_validate(existing.result)
            if existing is not None and existing.result is not None
            else None
        )
        now = datetime.now(UTC)
        inserted_rowcount = 0
        if existing is None:
            inserted = cast(
                CursorResult[Any],
                await self._session.execute(
                    insert(TicketAction)
                    .values(
                        id=uuid4(),
                        call_id=call_id,
                        ticket_id=result.ticket_id or "none",
                        action_type=result.ticket_action or "wrapup",
                        reason=result.reason,
                        consent_evidence=(
                            evidence.model_dump(mode="json")
                            if evidence is not None
                            else None
                        ),
                        result=result.model_dump(mode="json"),
                        idempotency_key=_wrapup_idempotency_key(call_id),
                        status="completed",
                        attempts=0,
                        created_at=now,
                        updated_at=now,
                        completed_at=now,
                    )
                    .on_conflict_do_nothing()
                ),
            )
            inserted_rowcount = inserted.rowcount
            if inserted_rowcount == 1:
                row.state = "ended"
                row.disposition = result.disposition
                row.ended_at = now
                row.updated_at = now
        await self._session.execute(
            insert(Notification)
            .values(
                id=uuid4(),
                call_id=call_id,
                channel="genesys_disposition",
                template_version="wrapup-v1",
                idempotency_key=_genesys_notification_key(call_id),
                delivery_state="pending",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing()
        )
        await self._session.commit()
        if existing_wrapup is not None:
            return existing_wrapup
        if inserted_rowcount == 1:
            return result
        stored = await self.get_wrapup_result(call_id)
        if stored is None:
            raise RuntimeError("wrap-up idempotency record is incomplete")
        return stored

    async def get_genesys_notification(self, call_id: UUID) -> NotificationRecord | None:
        columns = metadata.tables["notifications"].c
        result = await self._session.execute(
            select(Notification).where(
                columns.call_id == call_id,
                columns.channel == "genesys_disposition",
            )
        )
        row = result.scalar_one_or_none()
        return _notification_record(row) if row is not None else None

    async def record_notification_attempt(
        self, call_id: UUID, idempotency_key: str
    ) -> NotificationRecord:
        columns = metadata.tables["notifications"].c
        result = await self._session.execute(
            select(Notification).where(
                columns.call_id == call_id,
                columns.idempotency_key == idempotency_key,
                columns.channel == "genesys_disposition",
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise LookupError("notification not found")
        if row.delivery_state not in {"sent", "delivered", "completed"}:
            row.delivery_state = "pending"
            row.updated_at = datetime.now(UTC)
            await self._session.commit()
        return _notification_record(row)

    async def complete_notification(
        self,
        call_id: UUID,
        idempotency_key: str,
        delivery: DeliveryResult,
    ) -> NotificationRecord:
        if delivery.idempotency_key != idempotency_key:
            raise ValueError("delivery does not match the notification")
        columns = metadata.tables["notifications"].c
        result = await self._session.execute(
            select(Notification).where(
                columns.call_id == call_id,
                columns.idempotency_key == idempotency_key,
                columns.channel == "genesys_disposition",
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise LookupError("notification not found")
        now = datetime.now(UTC)
        row.delivery_state = delivery.state
        row.provider_reference = delivery.provider_reference
        row.delivered_at = (
            now if delivery.state in {"sent", "delivered", "completed"} else None
        )
        row.updated_at = now
        await self._session.commit()
        return _notification_record(row)

    async def _intent_row(self, idempotency_key: str) -> TicketAction | None:
        columns = metadata.tables["ticket_actions"].c
        result = await self._session.execute(
            select(TicketAction).where(columns.idempotency_key == idempotency_key)
        )
        return result.scalar_one_or_none()

    async def get_ticket_intent(self, idempotency_key: str) -> TicketIntent | None:
        row = await self._intent_row(idempotency_key)
        return _ticket_intent(row) if row is not None else None

    async def save_ticket_intent(self, intent: TicketIntent) -> TicketIntent:
        existing = await self._intent_row(intent.idempotency_key)
        if existing is None:
            now = datetime.now(UTC)
            await self._session.execute(
                insert(TicketAction)
                .values(
                    id=uuid4(),
                    call_id=intent.call_id,
                    ticket_id=intent.ticket_id,
                    action_type=intent.action_type,
                    expected_state=intent.expected_state,
                    expected_work_notes=intent.expected_work_notes,
                    reason=intent.reason,
                    consent_evidence=(
                        intent.consent_evidence.model_dump(mode="json")
                        if intent.consent_evidence is not None
                        else None
                    ),
                    idempotency_key=intent.idempotency_key,
                    status="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing()
            )
            await self._session.commit()
            existing = await self._intent_row(intent.idempotency_key)
        if existing is None:
            raise RuntimeError("ticket intent could not be persisted")
        if (
            existing.call_id != intent.call_id
            or existing.ticket_id != intent.ticket_id
            or existing.action_type != intent.action_type
        ):
            raise ValueError("ticket intent key is already bound")
        return _ticket_intent(existing)

    async def record_ticket_intent_attempt(
        self, idempotency_key: str
    ) -> TicketIntent:
        row = await self._intent_row(idempotency_key)
        if row is None:
            raise LookupError("ticket intent not found")
        if row.status != "pending":
            raise RuntimeError("ticket intent is not pending")
        now = datetime.now(UTC)
        row.attempts += 1
        row.last_attempt_at = now
        row.updated_at = now
        await self._session.commit()
        return _ticket_intent(row)

    async def complete_ticket_intent(
        self,
        idempotency_key: str,
        ticket: Ticket,
        *,
        provider_reference: str | None = None,
    ) -> TicketIntent:
        row = await self._intent_row(idempotency_key)
        if row is None:
            raise LookupError("ticket intent not found")
        now = datetime.now(UTC)
        row.status = "completed"
        row.result = ticket.model_dump(mode="json")
        row.provider_reference = provider_reference
        row.completed_at = now
        row.updated_at = now
        await self._session.commit()
        return _ticket_intent(row)

    async def fail_ticket_intent(
        self, idempotency_key: str, reason: str
    ) -> TicketIntent:
        row = await self._intent_row(idempotency_key)
        if row is None:
            raise LookupError("ticket intent not found")
        row.status = "failed"
        row.reason = reason
        row.updated_at = datetime.now(UTC)
        await self._session.commit()
        return _ticket_intent(row)

    async def release_webhook(self, *, provider: str, session_id: str, event: str) -> None:
        """Release a legacy dedup claim; call_ended now uses the transactional outbox."""

        columns = metadata.tables["webhook_events"].c
        await self._session.execute(
            delete(WebhookEvent).where(
                columns.provider == provider,
                columns.session_id == session_id,
                columns.event == event,
            )
        )
        await self._session.commit()

    async def record_webhook_in_transaction(
        self, event: WebhookEventCreate
    ) -> bool:
        """Insert a dedup record without committing the caller's surrounding transaction."""

        statement = (
            insert(WebhookEvent)
            .values(id=uuid4(), **event.model_dump())
            .on_conflict_do_nothing()
        )
        result = cast(
            CursorResult[Any],
            await self._session.execute(statement),
        )
        return result.rowcount == 1

    async def record_webhook(self, event: WebhookEventCreate) -> bool:
        recorded = await self.record_webhook_in_transaction(event)
        await self._session.commit()
        return recorded
