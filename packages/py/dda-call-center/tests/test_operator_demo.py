"""Synthetic operator demo seed tests (plan task 10).

Every identity, contact value, ticket, and key here is fixed and synthetic. The seed runs against a
disposable loopback Postgres database and the injectable in-memory ServiceNow mock; no real
provider, credential, or citizen datum is used.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from db.models.dda_call_center import (
    Call,
    CallIdentity,
    Notification,
    SurveyResponse as SurveyResponseRow,
    TicketAction,
    WrapupOutbox,
)
from db.models.operator_audit_event import OperatorAuditEvent as OperatorAuditEventRow
from dda_call_center.adapters.base import GatewayTimeoutError
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import Ticket, TicketUpdate
from dda_call_center.operator.actions import OperatorTicketService
from dda_call_center.operator.demo import (
    DEMO_CALL_IDS,
    DemoSeedError,
    demo_servicenow_gateway,
    demo_tickets,
    seed_operator_demo,
)
from dda_call_center.operator.read_models import (
    CallQueueFilter,
    CallQueueItem,
    OperatorReadService,
)
from dda_call_center.operator.repository import (
    OperatorActionRepository,
    OperatorRepository,
)
from dda_call_center.operator.session import OperatorPrincipal
from pg_support import database_url as database_url
from pg_support import sessions as sessions
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_EN_CALL_ID = DEMO_CALL_IDS[0]
_AR_DELIVERY_CALL_ID = DEMO_CALL_IDS[1]
_AR_REVIEW_CALL_ID = DEMO_CALL_IDS[2]
_TICKET_ID = "INC-DEMO-0001"


class _WriteFailingGateway(MockServiceNowGateway):
    """A seeded mock whose ticket writes fail; reads still answer the seeded tickets."""

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        self.update_calls.append((ticket_id, request))
        raise GatewayTimeoutError("synthetic provider timeout")

    def replace_notes(self, ticket_id: str, notes: str) -> None:
        current = self._tickets[ticket_id]
        self._tickets[ticket_id] = current.model_copy(update={"work_notes": notes})


def _principal() -> OperatorPrincipal:
    return OperatorPrincipal(
        session_id=uuid.uuid4(),
        operator_id="synthetic-operator",
        role="operator",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


async def _row_counts(
    sessions: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    tables = {
        "calls": Call,
        "call_identities": CallIdentity,
        "wrapup_outbox": WrapupOutbox,
        "ticket_actions": TicketAction,
        "notifications": Notification,
        "survey_responses": SurveyResponseRow,
        "operator_audit_events": OperatorAuditEventRow,
    }
    async with sessions() as session:
        counts: dict[str, int] = {}
        for name, model in tables.items():
            counts[name] = (
                await session.scalar(select(func.count()).select_from(model)) or 0
            )
    return counts


@pytest.mark.asyncio
async def test_seed_operator_demo_is_idempotent_across_repeated_runs(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    gateway = demo_servicenow_gateway()
    async with sessions() as session:
        first = await seed_operator_demo(session, gateway)

    assert first.created is True
    assert first.call_ids == list(DEMO_CALL_IDS)
    assert len(set(first.call_ids)) == 3
    counts_after_first = await _row_counts(sessions)
    assert counts_after_first["calls"] == 3
    assert counts_after_first["call_identities"] == 3
    assert counts_after_first["wrapup_outbox"] == 3
    assert counts_after_first["notifications"] >= 3
    assert counts_after_first["survey_responses"] == 3
    reads_after_first = list(gateway.get_calls)

    async with sessions() as session:
        second = await seed_operator_demo(session, gateway)
        third = await seed_operator_demo(session, gateway)

    assert second.created is False
    assert third.created is False
    assert second.call_ids == first.call_ids
    assert third.call_ids == first.call_ids
    # Repeated runs update nothing, duplicate nothing, and never touch the provider.
    assert await _row_counts(sessions) == counts_after_first
    assert gateway.get_calls == reads_after_first
    assert gateway.create_calls == []
    assert gateway.update_calls == []
    assert gateway.escalate_calls == []
    assert gateway.close_calls == []


@pytest.mark.asyncio
async def test_seed_operator_demo_fails_closed_without_matching_provider_tickets(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    gateway = MockServiceNowGateway()
    async with sessions() as session:
        with pytest.raises(DemoSeedError) as caught:
            await seed_operator_demo(session, gateway)

    # The failure is value-free: it names no ticket, call, or identity value.
    message = str(caught.value)
    assert message
    assert "INC-DEMO" not in message
    assert "example.invalid" not in message
    assert "+9715" not in message
    counts = await _row_counts(sessions)
    assert all(count == 0 for count in counts.values())


@pytest.mark.asyncio
async def test_seeded_queue_lists_english_and_arabic_calls(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    gateway = demo_servicenow_gateway()
    async with sessions() as session:
        await seed_operator_demo(session, gateway)

    async with sessions() as session:
        items = await OperatorReadService(session, gateway).list_calls(
            CallQueueFilter()
        )
    assert {item.call_id for item in items} == set(DEMO_CALL_IDS)
    languages = {item.call_id: item.language for item in items}
    assert languages[_EN_CALL_ID] == "en"
    assert languages[_AR_DELIVERY_CALL_ID] == "ar"
    assert languages[_AR_REVIEW_CALL_ID] == "ar"
    # The queue DTO carries no contact, identity-subject, token, or provider fields.
    assert set(CallQueueItem.model_fields) == {
        "call_id",
        "created_at",
        "language",
        "disposition",
        "ticket_count",
        "delivery_health",
        "review_state",
    }

    async with sessions() as session:
        arabic = await OperatorReadService(session, gateway).list_calls(
            CallQueueFilter(language="ar")
        )
        english = await OperatorReadService(session, gateway).list_calls(
            CallQueueFilter(language="en")
        )
    assert {item.call_id for item in arabic} == {
        _AR_DELIVERY_CALL_ID,
        _AR_REVIEW_CALL_ID,
    }
    assert {item.call_id for item in english} == {_EN_CALL_ID}


@pytest.mark.asyncio
async def test_seeded_delivery_failure_and_wrapup_flag_require_review(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    gateway = demo_servicenow_gateway()
    async with sessions() as session:
        await seed_operator_demo(session, gateway)

    async with sessions() as session:
        service = OperatorReadService(session, gateway)
        items = {
            item.call_id: item for item in await service.list_calls(CallQueueFilter())
        }
        open_detail = await service.get_call(_EN_CALL_ID)
        failed_detail = await service.get_call(_AR_DELIVERY_CALL_ID)
        flagged_detail = await service.get_call(_AR_REVIEW_CALL_ID)

    assert items[_EN_CALL_ID].delivery_health == "sent"
    assert items[_EN_CALL_ID].review_state == "open"
    assert items[_EN_CALL_ID].ticket_count == 1
    # The delivery-failure example: a failed SMS makes the Arabic call review-required.
    assert items[_AR_DELIVERY_CALL_ID].delivery_health == "failed"
    assert items[_AR_DELIVERY_CALL_ID].review_state == "required"
    # The wrap-up review flag is a second, independent review path.
    assert items[_AR_REVIEW_CALL_ID].delivery_health == "sent"
    assert items[_AR_REVIEW_CALL_ID].review_state == "required"

    assert open_detail.review_state == "open"
    assert open_detail.language == "en"
    assert open_detail.tickets[0].ticket_id == _TICKET_ID
    assert open_detail.summary is not None
    assert failed_detail.review_state == "required"
    assert failed_detail.language == "ar"
    assert any(
        event.channel == "sms" and event.state == "failed"
        for event in failed_detail.delivery
    )
    assert flagged_detail.review_state == "required"
    assert flagged_detail.language == "ar"


@pytest.mark.asyncio
async def test_seeded_contact_reveal_returns_full_synthetic_identity(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    gateway = demo_servicenow_gateway()
    async with sessions() as session:
        await seed_operator_demo(session, gateway)

    async with sessions() as session:
        service = OperatorReadService(session, gateway)
        english = await service.reveal_contact(_EN_CALL_ID, _principal())
        arabic = await service.reveal_contact(_AR_DELIVERY_CALL_ID, _principal())

    assert english.full_name == "Synthetic Demo Caller One"
    assert english.email == "synthetic.demo.caller.one@example.invalid"
    assert english.phone_number == "+971500000001"
    assert arabic.full_name == "عميلة تجريبية اصطناعية"
    assert arabic.email == "synthetic.demo.caller.two@example.invalid"
    assert arabic.phone_number == "+971500000002"

    # The reveal audit event is append-only and carries none of the revealed values.
    async with sessions() as session:
        events = await OperatorRepository(session).list_audit_events(_EN_CALL_ID)
    assert len(events) == 1
    event = events[0]
    assert event.action == "contact_reveal"
    assert event.status == "completed"
    assert event.operator_id == "synthetic-operator"
    assert event.call_id == _EN_CALL_ID
    serialized = event.model_dump_json()
    for revealed in (
        english.full_name,
        english.email,
        english.phone_number,
    ):
        assert revealed is not None
        assert revealed not in serialized


@pytest.mark.asyncio
async def test_provider_failure_preserves_review_without_blind_retry(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """The seeded demo data keeps the Task 5 guarantee: failure preserves review, never a blind retry."""

    gateway = _WriteFailingGateway(demo_tickets())
    async with sessions() as session:
        await seed_operator_demo(session, gateway)

    key = "operator:work-note:demo-provider-failure"
    async with sessions() as session:
        failed = await OperatorTicketService(session, gateway).add_work_note(
            _principal(),
            _EN_CALL_ID,
            _TICKET_ID,
            "Synthetic demo note",
            "Synthetic demo reason",
            "demo-provider-failure",
        )
    assert failed.status == "failed"
    async with sessions() as session:
        stored = await OperatorActionRepository(session).get_action(key)
    assert stored is not None
    assert stored.intent.status == "failed"
    assert stored.audit.status == "failed"
    assert stored.intent.reason == "Synthetic demo reason"
    assert stored.audit.reason == "Synthetic demo reason"

    # A concurrent change makes the uncertain outcome a review conflict. Neither this retry
    # nor a later one may blindly repeat the provider write or replace the original reason.
    gateway.replace_notes(_TICKET_ID, "Concurrent human notes")
    async with sessions() as session:
        service = OperatorTicketService(session, gateway)
        review = await service.add_work_note(
            _principal(),
            _EN_CALL_ID,
            _TICKET_ID,
            "Synthetic demo note",
            "A replacement reason must not be persisted",
            "demo-provider-failure",
        )
        again = await service.add_work_note(
            _principal(),
            _EN_CALL_ID,
            _TICKET_ID,
            "Synthetic demo note",
            "Synthetic demo reason",
            "demo-provider-failure",
        )

    assert review.status == "review"
    assert again.status == "review"
    assert len(gateway.update_calls) == 1
    async with sessions() as session:
        stored = await OperatorActionRepository(session).get_action(key)
    assert stored is not None
    assert stored.intent.status == "review"
    assert stored.audit.status == "review"
    assert stored.intent.reason == "Synthetic demo reason"
    assert stored.audit.reason == "Synthetic demo reason"
    # The failed write never completed, so no provider result was persisted.
    assert stored.intent.result is None
