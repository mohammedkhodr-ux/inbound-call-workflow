"""Privacy-bound operator queue/detail reads (plan task 4).

Postgres supplies call, wrap-up, consent, notification, and survey context. ServiceNow supplies
only the approved ticket projection fields. Internal persistence records are mapped field-by-field
into the public DTOs below, so identity subjects, contact details, call-session IDs, tokens,
webhook material, idempotency keys, and provider references never become initial API payloads.
"""

import asyncio
from datetime import datetime
from typing import Literal
from uuid import UUID

from dda_call_center.adapters.base import ServiceNowGateway
from dda_call_center.models import DTO, ConsentEvidence
from dda_call_center.operator.models import OperatorAuditEvent
from dda_call_center.operator.repository import OperatorCallRead, OperatorRepository
from dda_call_center.operator.session import OperatorPrincipal
from dda_call_center.repositories import CallRepository
from dda_call_center.services.notifications import SurveyResponse
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

ReviewState = Literal["open", "required"]
ReviewFilter = Literal["all", "open", "required"]
DeliveryHealth = Literal["sent", "pending", "failed"]

_MAX_QUEUE_ROWS = 50
_MAX_TICKET_PROJECTIONS = 5
_DELIVERED_STATES = frozenset({"sent", "delivered", "completed", "skipped"})


class CallQueueFilter(DTO):
    review_state: ReviewFilter = "all"
    language: str | None = Field(default=None, min_length=1, max_length=16)
    disposition: str | None = Field(default=None, min_length=1, max_length=64)
    limit: int = Field(default=50, ge=1, le=_MAX_QUEUE_ROWS)


class CallQueueItem(DTO):
    call_id: UUID
    created_at: datetime
    language: str = Field(min_length=1)
    disposition: str | None = None
    ticket_count: int | None = Field(default=None, ge=0)
    delivery_health: DeliveryHealth
    review_state: ReviewState


class TicketProjection(DTO):
    ticket_id: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    state: str = Field(min_length=1)
    sentiment: str | None = Field(default=None, min_length=1)
    work_notes: str | None = None


class DeliveryEvent(DTO):
    channel: str = Field(min_length=1)
    state: str = Field(min_length=1)
    created_at: datetime
    updated_at: datetime
    delivered_at: datetime | None = None


class CallDetail(DTO):
    call_id: UUID
    language: str = Field(min_length=1)
    summary: str | None = None
    tickets: list[TicketProjection]
    consent_evidence: ConsentEvidence | None = None
    delivery: list[DeliveryEvent]
    survey: SurveyResponse | None = None
    review_state: ReviewState


class ContactDetails(DTO):
    """The only operator DTO permitted to contain full synthetic contact fields."""

    full_name: str | None = Field(default=None, min_length=1)
    email: str | None = Field(default=None, min_length=1)
    phone_number: str | None = Field(default=None, min_length=1)


class OperatorCallNotFound(LookupError):
    """A value-free missing-queue-call error safe to map to HTTP 404."""


class OperatorReadService:
    def __init__(self, session: AsyncSession, servicenow: ServiceNowGateway) -> None:
        self._calls = CallRepository(session)
        self._repository = OperatorRepository(session)
        self._servicenow = servicenow

    async def list_calls(self, filter: CallQueueFilter) -> list[CallQueueItem]:
        """Filter bounded newest-first pages before applying the requested queue limit."""

        items: list[CallQueueItem] = []
        offset = 0
        while True:
            batch_limit = (
                filter.limit if filter.review_state == "all" else _MAX_QUEUE_ROWS
            )
            records = await self._repository.list_call_reads(
                language=filter.language,
                disposition=filter.disposition,
                limit=batch_limit,
                offset=offset,
            )
            # Await each page before reading the next so the five-projection bound
            # remains queue-wide across batches as well as within one batch.
            projections = await self._project_records(records)
            for record, (tickets, projection_failed) in zip(
                records, projections, strict=True
            ):
                item = CallQueueItem(
                    call_id=record.call.id,
                    created_at=record.call.created_at,
                    language=record.call.language,
                    disposition=record.call.disposition,
                    ticket_count=None if projection_failed else len(tickets),
                    delivery_health=self._delivery_health(record),
                    review_state=self._review_state(record, projection_failed),
                )
                if filter.review_state in ("all", item.review_state):
                    items.append(item)
                    if len(items) == filter.limit:
                        return items
            if filter.review_state == "all" or len(records) < batch_limit:
                return items
            offset += len(records)

    async def get_call(self, call_id: UUID) -> CallDetail:
        record = await self._repository.get_call_read(call_id)
        if record is None:
            raise OperatorCallNotFound("operator call not found")
        projections = await self._project_records([record])
        tickets, projection_failed = projections[0]
        wrapup = record.wrapup
        return CallDetail(
            call_id=record.call.id,
            language=record.call.language,
            summary=wrapup.summary.summary if wrapup and wrapup.summary else None,
            tickets=tickets,
            consent_evidence=wrapup.consent_evidence if wrapup else None,
            delivery=[
                DeliveryEvent(
                    channel=notification.channel,
                    state=notification.delivery_state,
                    created_at=notification.created_at,
                    updated_at=notification.updated_at,
                    delivered_at=notification.delivered_at,
                )
                for notification in record.notifications
            ],
            survey=record.survey,
            review_state=self._review_state(record, projection_failed),
        )

    async def reveal_contact(
        self, call_id: UUID, principal: OperatorPrincipal
    ) -> ContactDetails:
        """Commit a value-free audit event before returning any full contact field."""

        record = await self._repository.get_call_read(call_id)
        if record is None:
            raise OperatorCallNotFound("operator call not found")
        identity = await self._calls.get_identity(call_id)
        if identity is None:
            raise OperatorCallNotFound("operator call contact not found")
        await self._repository.append_audit(
            OperatorAuditEvent(
                operator_id=principal.operator_id,
                action="contact_reveal",
                call_id=call_id,
                status="completed",
            )
        )
        return ContactDetails(
            full_name=identity.full_name,
            email=identity.email,
            phone_number=identity.phone_number,
        )

    async def _project_records(
        self, records: list[OperatorCallRead]
    ) -> list[tuple[list[TicketProjection], bool]]:
        """Project every candidate ticket through one queue-wide bounded semaphore."""

        semaphore = asyncio.Semaphore(_MAX_TICKET_PROJECTIONS)

        async def project(ticket_id: str) -> TicketProjection | None:
            async with semaphore:
                try:
                    ticket = await self._servicenow.get_ticket(ticket_id)
                    return TicketProjection(
                        ticket_id=ticket.ticket_id,
                        subject=ticket.subject,
                        state=ticket.state,
                        sentiment=ticket.sentiment,
                        work_notes=ticket.work_notes,
                    )
                except Exception:
                    # Provider and malformed-projection failures require review, never a
                    # value-bearing error or an unbounded retry in the read path.
                    return None

        pairs = [
            (index, ticket_id)
            for index, record in enumerate(records)
            for ticket_id in self._ticket_ids(record)
        ]
        projected = await asyncio.gather(
            *(project(ticket_id) for _, ticket_id in pairs)
        )
        tickets_by_record: list[list[TicketProjection]] = [
            [] for _ in records
        ]
        failed = [False for _ in records]
        for (index, _), ticket in zip(pairs, projected, strict=True):
            if ticket is None:
                failed[index] = True
            else:
                tickets_by_record[index].append(ticket)
        return [
            (tickets_by_record[index], failed[index])
            for index in range(len(records))
        ]

    @staticmethod
    def _ticket_ids(record: OperatorCallRead) -> tuple[str, ...]:
        """Unique real ticket IDs; the wrap-up placeholder is not a ServiceNow ticket."""

        return tuple(
            dict.fromkeys(
                intent.ticket_id
                for intent in record.ticket_intents
                if intent.ticket_id and intent.ticket_id != "none"
            )
        )

    @staticmethod
    def _delivery_health(record: OperatorCallRead) -> DeliveryHealth:
        states = [notification.delivery_state for notification in record.notifications]
        if "failed" in states:
            return "failed"
        if not states or any(state not in _DELIVERED_STATES for state in states):
            return "pending"
        return "sent"

    @classmethod
    def _review_state(
        cls, record: OperatorCallRead, projection_failed: bool
    ) -> ReviewState:
        wrapup = record.wrapup
        if projection_failed:
            return "required"
        if (
            record.outbox_state != "completed"
            or wrapup is None
            or wrapup.review_required
        ):
            return "required"
        if any(intent.status != "completed" for intent in record.ticket_intents):
            return "required"
        if cls._delivery_health(record) in ("failed", "pending"):
            return "required"
        return "open"
