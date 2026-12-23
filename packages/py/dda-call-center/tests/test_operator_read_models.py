"""Live-Postgres contract tests for operator call read models (plan task 4)."""

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from db.models.dda_call_center import (
    CallContextToken,
    CallIdentity,
    CallSession as CallSessionRow,
    Notification,
    OIDCState,
    SurveyResponse as SurveyResponseRow,
    TicketAction,
    WrapupOutbox,
)
from dda_call_center.adapters.base import GatewayResponseError
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import (
    CallCreate,
    CallSummary,
    ConsentEvidence,
    Ticket,
    WrapupResult,
)
from dda_call_center.operator.read_models import (
    CallQueueFilter,
    OperatorCallNotFound,
    OperatorReadService,
)
from dda_call_center.operator.repository import OperatorRepository
from dda_call_center.operator.session import OperatorPrincipal
from dda_call_center.repositories import CallRepository
from pg_support import database_url as database_url
from pg_support import sessions as sessions
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@dataclass(frozen=True)
class _SeededCall:
    call_id: uuid.UUID
    ticket_ids: tuple[str, ...]
    mistral_session_id: str


async def _seed_call(
    sessions: async_sessionmaker[AsyncSession],
    *,
    language: str = "en",
    disposition: str | None = "closed",
    outbox_state: str = "completed",
    include_wrapup: bool = True,
    review_required: bool = False,
    extra_intent_status: str | None = None,
    delivery_state: str | None = "sent",
    ticket_count: int = 1,
    with_identity: bool = True,
    with_survey: bool = True,
    with_outbox: bool = True,
    with_voice_secrets: bool = False,
) -> _SeededCall:
    mistral_session_id = f"synthetic-call-session-{uuid.uuid4().hex}"
    async with sessions() as session:
        call = await CallRepository(session).create(
            CallCreate(
                genesys_conversation_id=f"synthetic-genesys-{uuid.uuid4().hex}",
                mistral_session_id=mistral_session_id,
                language=language,
                state="ended",
                disposition=disposition,
            )
        )
        call_id = call.id
        ticket_ids = tuple(f"INC-{call_id.hex[:8]}-{index}" for index in range(ticket_count))
        summary = CallSummary(
            language=language,
            summary="caller: Synthetic grounded quote",
            disposition=disposition or "review_required",
            ticket_id=ticket_ids[0] if ticket_ids else None,
            sentiment=None,
        )
        evidence = ConsentEvidence(
            ticket_id=ticket_ids[0] if ticket_ids else "INC-NONE",
            question="Synthetic consent question",
            answer="Yes",
            turn_index=0,
        )
        wrapup = WrapupResult(
            call_id=call_id,
            disposition=disposition or "review_required",
            ticket_action="close" if ticket_ids else None,
            ticket_id=ticket_ids[0] if ticket_ids else None,
            review_required=review_required,
            summary=summary,
            consent_evidence=evidence,
        )
        now = datetime.now(UTC)
        if with_identity:
            session.add(
                CallIdentity(
                    call_id=call_id,
                    subject=f"synthetic-subject-{call_id.hex}",
                    full_name="Synthetic Caller",
                    email="synthetic.caller@example.invalid",
                    phone_number="+971500000000",
                    authenticated_at=now,
                )
            )
        if with_voice_secrets:
            session.add_all(
                [
                    OIDCState(
                        call_id=call_id,
                        state_hash=uuid.uuid4().hex,
                        nonce=f"synthetic-nonce-{call_id.hex}",
                        code_verifier=f"synthetic-pkce-{call_id.hex}-0123456789",
                        redirect_uri="https://synthetic.invalid/oidc/callback",
                        expires_at=now + timedelta(hours=1),
                    ),
                    CallContextToken(
                        token_hash=uuid.uuid4().hex,
                        call_id=call_id,
                        expires_at=now + timedelta(hours=1),
                    ),
                    CallSessionRow(
                        session_id_hash=uuid.uuid4().hex,
                        call_id=call_id,
                        expires_at=now + timedelta(hours=1),
                        allowed_actions=[],
                    ),
                ]
            )
        if with_outbox:
            session.add(
                WrapupOutbox(
                    call_id=call_id,
                    session_id=f"synthetic-outbox-session-{call_id.hex}",
                    event="call_ended",
                    payload_hash=f"synthetic-webhook-secret-{call_id.hex}",
                    execution_id=f"synthetic-execution-{call_id.hex}",
                    state=outbox_state,
                    attempts=0,
                    result=wrapup.model_dump(mode="json") if include_wrapup else None,
                    completed_at=now if outbox_state == "completed" else None,
                )
            )
        session.add(
            TicketAction(
                call_id=call_id,
                ticket_id=ticket_ids[0] if ticket_ids else "none",
                action_type="wrapup",
                idempotency_key=f"wrapup:{call_id}",
                status="completed",
                result=wrapup.model_dump(mode="json") if include_wrapup else None,
                consent_evidence=evidence.model_dump(mode="json"),
                attempts=0,
                created_at=now,
                updated_at=now,
                completed_at=now,
            )
        )
        for index, ticket_id in enumerate(ticket_ids[1:], start=1):
            session.add(
                TicketAction(
                    call_id=call_id,
                    ticket_id=ticket_id,
                    action_type="work_note",
                    idempotency_key=f"synthetic-intent-{call_id.hex}-{index}",
                    status="completed",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                    completed_at=now,
                )
            )
        if extra_intent_status is not None:
            session.add(
                TicketAction(
                    call_id=call_id,
                    ticket_id=ticket_ids[0] if ticket_ids else "INC-NONE",
                    action_type="work_note",
                    idempotency_key=f"synthetic-extra-intent-{call_id.hex}",
                    status=extra_intent_status,
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
        if delivery_state is not None:
            session.add(
                Notification(
                    call_id=call_id,
                    channel="genesys_disposition",
                    template_version="wrapup-v1",
                    idempotency_key=f"synthetic-delivery-{call_id.hex}",
                    delivery_state=delivery_state,
                    provider_reference="synthetic-provider-reference",
                    created_at=now,
                    updated_at=now,
                    delivered_at=now if delivery_state == "sent" else None,
                )
            )
        if with_survey:
            session.add(
                SurveyResponseRow(
                    call_id=call_id,
                    rating=5,
                    comment="Synthetic survey comment",
                    submitted_at=now,
                )
            )
        await session.commit()
    return _SeededCall(
        call_id=call_id,
        ticket_ids=ticket_ids,
        mistral_session_id=mistral_session_id,
    )


def _ticket(ticket_id: str, *, state: str = "closed") -> Ticket:
    return Ticket(
        ticket_id=ticket_id,
        subject="Synthetic password reset",
        description="Synthetic provider description must not be exposed",
        state=state,
        sentiment="negative",
        work_notes="Synthetic baseline work note",
    )


def _gateway_for(seeded: list[_SeededCall]) -> MockServiceNowGateway:
    return MockServiceNowGateway(
        [_ticket(ticket_id) for call in seeded for ticket_id in call.ticket_ids]
    )


class _SelectiveFailureGateway(MockServiceNowGateway):
    def __init__(self, tickets: list[Ticket], failed_id: str) -> None:
        super().__init__(tickets)
        self._failed_id = failed_id

    async def get_ticket(self, ticket_id: str) -> Ticket:
        if ticket_id == self._failed_id:
            raise GatewayResponseError("synthetic projection failure")
        return await super().get_ticket(ticket_id)


class _ConcurrencyGateway(MockServiceNowGateway):
    def __init__(self, tickets: list[Ticket]) -> None:
        super().__init__(tickets)
        self.active = 0
        self.max_active = 0

    async def get_ticket(self, ticket_id: str) -> Ticket:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.01)
            return await super().get_ticket(ticket_id)
        finally:
            self.active -= 1


def _principal(call_id: uuid.UUID) -> OperatorPrincipal:
    return OperatorPrincipal(
        session_id=uuid.uuid4(),
        operator_id="synthetic-operator",
        role="operator",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


@pytest.mark.asyncio
async def test_queue_filters_review_mapping_and_outbox_membership(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    open_call = await _seed_call(sessions)
    incomplete = await _seed_call(sessions, outbox_state="pending")
    flagged = await _seed_call(sessions, review_required=True)
    intent = await _seed_call(sessions, extra_intent_status="pending")
    failed = await _seed_call(sessions, delivery_state="failed")
    pending = await _seed_call(sessions, delivery_state="pending")
    projection = await _seed_call(sessions)
    arabic = await _seed_call(sessions, language="ar", disposition="review_required")
    without_outbox = await _seed_call(sessions, with_outbox=False)
    seeded = [
        open_call,
        incomplete,
        flagged,
        intent,
        failed,
        pending,
        projection,
        arabic,
        without_outbox,
    ]
    gateway = _SelectiveFailureGateway(
        [_ticket(ticket_id) for call in seeded for ticket_id in call.ticket_ids],
        projection.ticket_ids[0],
    )
    async with sessions() as session:
        service = OperatorReadService(session, gateway)
        items = await service.list_calls(CallQueueFilter())
        by_id = {item.call_id: item for item in items}

        assert without_outbox.call_id not in by_id
        assert by_id[open_call.call_id].review_state == "open"
        for call in (incomplete, flagged, intent, failed, pending, projection):
            assert by_id[call.call_id].review_state == "required"
        assert by_id[projection.call_id].ticket_count is None
        assert by_id[failed.call_id].delivery_health == "failed"
        assert by_id[pending.call_id].delivery_health == "pending"
        payload = by_id[open_call.call_id].model_dump(mode="json")
        created_at = payload.pop("created_at")
        assert datetime.fromisoformat(created_at.replace("Z", "+00:00")) == by_id[
            open_call.call_id
        ].created_at
        assert payload == {
            "call_id": str(open_call.call_id),
            "language": "en",
            "disposition": "closed",
            "ticket_count": 1,
            "delivery_health": "sent",
            "review_state": "open",
        }

        required = await service.list_calls(CallQueueFilter(review_state="required"))
        opened = await service.list_calls(CallQueueFilter(review_state="open"))
        filtered = await service.list_calls(
            CallQueueFilter(language="ar", disposition="review_required")
        )
        limited = await service.list_calls(CallQueueFilter(limit=1))

    assert {item.call_id for item in required} == {
        incomplete.call_id,
        flagged.call_id,
        intent.call_id,
        failed.call_id,
        pending.call_id,
        projection.call_id,
    }
    assert {item.call_id for item in opened} == {open_call.call_id, arabic.call_id}
    assert [item.call_id for item in filtered] == [arabic.call_id]
    assert len(limited) == 1


@pytest.mark.asyncio
async def test_queue_filters_review_before_limit_and_fills_from_older_calls(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    older_open = await _seed_call(sessions)
    newest_required = await _seed_call(sessions, delivery_state="failed")
    gateway = _gateway_for([older_open, newest_required])
    async with sessions() as session:
        service = OperatorReadService(session, gateway)
        newest_first = await service.list_calls(CallQueueFilter(limit=2))
        items = await service.list_calls(CallQueueFilter(review_state="open", limit=1))

    assert [item.call_id for item in newest_first] == [
        newest_required.call_id,
        older_open.call_id,
    ]
    assert newest_first[0].review_state == "required"
    assert [item.call_id for item in items] == [older_open.call_id]


@pytest.mark.asyncio
async def test_detail_reads_postgres_and_servicenow_without_internal_fields(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = await _seed_call(sessions, with_voice_secrets=True)
    gateway = _gateway_for([seeded])
    async with sessions() as session:
        detail = await OperatorReadService(session, gateway).get_call(seeded.call_id)

    assert detail.summary == "caller: Synthetic grounded quote"
    assert detail.consent_evidence is not None
    assert detail.consent_evidence.answer == "Yes"
    assert detail.survey is not None
    assert detail.survey.rating == 5
    assert detail.survey.comment == "Synthetic survey comment"
    assert [(event.channel, event.state) for event in detail.delivery] == [
        ("genesys_disposition", "sent")
    ]
    assert len(detail.tickets) == 1
    ticket = detail.tickets[0]
    assert ticket.ticket_id == seeded.ticket_ids[0]
    assert ticket.subject == "Synthetic password reset"
    assert ticket.state == "closed"
    assert ticket.sentiment == "negative"
    assert ticket.work_notes == "Synthetic baseline work note"

    payload = detail.model_dump(mode="json")
    assert set(payload) == {
        "call_id",
        "language",
        "summary",
        "tickets",
        "consent_evidence",
        "delivery",
        "survey",
        "review_state",
    }
    serialized = json.dumps(payload)
    for forbidden in (
        "Synthetic Caller",
        "synthetic.caller@example.invalid",
        "+971500000000",
        f"synthetic-subject-{seeded.call_id.hex}",
        seeded.mistral_session_id,
        f"synthetic-outbox-session-{seeded.call_id.hex}",
        f"synthetic-nonce-{seeded.call_id.hex}",
        f"synthetic-pkce-{seeded.call_id.hex}",
        f"synthetic-webhook-secret-{seeded.call_id.hex}",
        "Synthetic provider description must not be exposed",
        "synthetic-provider-reference",
        "synthetic-delivery-",
    ):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_projection_failure_marks_detail_for_review(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = await _seed_call(sessions)
    gateway = MockServiceNowGateway(
        [_ticket(seeded.ticket_ids[0])],
        error=GatewayResponseError("synthetic provider unavailable"),
    )
    async with sessions() as session:
        service = OperatorReadService(session, gateway)
        item = (await service.list_calls(CallQueueFilter()))[0]
        detail = await service.get_call(seeded.call_id)

    assert item.ticket_count is None
    assert item.review_state == "required"
    assert detail.review_state == "required"
    assert detail.tickets == []


@pytest.mark.asyncio
async def test_queue_limit_and_ticket_projection_concurrency_are_bounded(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = [await _seed_call(sessions, ticket_count=2) for _ in range(55)]
    gateway = _ConcurrencyGateway(
        [_ticket(ticket_id) for call in seeded for ticket_id in call.ticket_ids]
    )
    async with sessions() as session:
        items = await OperatorReadService(session, gateway).list_calls(
            CallQueueFilter(limit=50)
        )

    assert len(items) == 50
    assert all(item.ticket_count == 2 for item in items)
    assert 1 < gateway.max_active <= 5


@pytest.mark.asyncio
async def test_get_call_not_found_is_value_free(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    missing_id = uuid.uuid4()
    without_outbox = await _seed_call(sessions, with_outbox=False)
    async with sessions() as session:
        service = OperatorReadService(session, MockServiceNowGateway())
        for call_id in (missing_id, without_outbox.call_id):
            with pytest.raises(OperatorCallNotFound) as exc_info:
                await service.get_call(call_id)
            assert str(call_id) not in str(exc_info.value)


@pytest.mark.asyncio
async def test_contact_reveal_appends_audit_without_revealed_values(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    seeded = await _seed_call(sessions)
    principal = _principal(seeded.call_id)
    async with sessions() as session:
        service = OperatorReadService(session, MockServiceNowGateway())
        contact = await service.reveal_contact(seeded.call_id, principal)
        events = await OperatorRepository(session).list_audit_events(seeded.call_id)

    assert contact.model_dump() == {
        "full_name": "Synthetic Caller",
        "email": "synthetic.caller@example.invalid",
        "phone_number": "+971500000000",
    }
    assert len(events) == 1
    event = events[0]
    assert event.action == "contact_reveal"
    assert event.status == "completed"
    assert event.operator_id == "synthetic-operator"
    assert event.call_id == seeded.call_id
    assert event.ticket_id is None
    assert event.reason is None
    assert event.idempotency_key is None
    assert event.provider_reference is None
    serialized = json.dumps(event.model_dump(mode="json"))
    for revealed in contact.model_dump().values():
        assert revealed not in serialized
    assert f"synthetic-subject-{seeded.call_id.hex}" not in serialized


def test_call_queue_filter_validates_bounded_limit() -> None:
    assert CallQueueFilter(limit=1).limit == 1
    assert CallQueueFilter(limit=50).limit == 50
    for limit in (0, 51):
        with pytest.raises(ValidationError):
            CallQueueFilter(limit=limit)
