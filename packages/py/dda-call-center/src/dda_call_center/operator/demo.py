"""Synthetic operator demo seed (plan task 10).

Every value here is fixed and synthetic: reserved UUIDs, ``*.invalid`` mailboxes, the
+9715000000xx synthetic phone range, and in-memory mock tickets. The seed writes the Postgres
rows the operator queue, detail, contact-reveal, and ticket-action surfaces read — calls,
identities, wrap-up results, WrapupOutbox rows, ticket intents, notifications, and survey
responses — and verifies that the injectable ServiceNow gateway holds the matching mock
tickets. It never contacts a real provider and never uses real credentials or citizen data.

Idempotency: all primary and unique keys are fixed, every insert is ``ON CONFLICT DO NOTHING``,
and a run that finds the demo calls already present returns ``created=False`` without writing
or touching the provider at all. ``python -m dda_call_center.operator.demo`` seeds the
database named by ``DATABASE_URL`` (loopback only in this workspace).
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from db import metadata
from db.models.dda_call_center import (
    Call,
    CallIdentity,
    Notification,
    SurveyResponse as SurveyResponseRow,
    TicketAction,
    WrapupOutbox,
)
from dda_call_center.adapters.base import GatewayError, ServiceNowGateway
from dda_call_center.adapters.mocks import MockServiceNowGateway
from dda_call_center.models import (
    DTO,
    CallSummary,
    ConsentEvidence,
    Ticket,
    WrapupResult,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool


class DemoSeedError(RuntimeError):
    """A demo seed failure with a deliberately value-free message."""


class DemoSeedResult(DTO):
    """The outcome of one seed run; ``created`` reports whether this run inserted data."""

    call_ids: list[UUID]
    created: bool


def _fixed_uuid(kind: int, index: int) -> UUID:
    """A deterministic synthetic UUID: reserved-looking, stable across runs and machines."""

    return UUID(f"5eed{kind:04x}-0000-4000-8000-{index:012d}")


DEMO_CALL_IDS: tuple[UUID, UUID, UUID] = (
    _fixed_uuid(0, 1),
    _fixed_uuid(0, 2),
    _fixed_uuid(0, 3),
)

_TICKET_IDS = ("INC-DEMO-0001", "INC-DEMO-0002", "INC-DEMO-0003")


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 23, hour, minute, tzinfo=UTC)


def _payload_hash(label: str) -> str:
    return hashlib.sha256(f"synthetic-demo-{label}".encode()).hexdigest()


@dataclass(frozen=True)
class _DemoCall:
    """Every fixed value one synthetic demo call needs across all seeded tables."""

    index: int
    language: str
    disposition: str
    subject: str
    full_name: str
    email: str
    phone_number: str
    summary: str
    sentiment: str | None
    consent_question: str
    consent_answer: str
    consent_turn: int
    review_required: bool
    survey_rating: int
    survey_comment: str
    sms_state: str
    created_at: datetime
    ended_at: datetime

    @property
    def call_id(self) -> UUID:
        return DEMO_CALL_IDS[self.index - 1]

    @property
    def ticket_id(self) -> str:
        return _TICKET_IDS[self.index - 1]


_DEMO_CALLS: tuple[_DemoCall, ...] = (
    _DemoCall(
        index=1,
        language="en",
        disposition="closed",
        subject="synthetic-demo-subject-0001",
        full_name="Synthetic Demo Caller One",
        email="synthetic.demo.caller.one@example.invalid",
        phone_number="+971500000001",
        summary="caller: Synthetic grounded quote about a password reset",
        sentiment="negative",
        consent_question="Synthetic consent question one",
        consent_answer="Yes",
        consent_turn=0,
        review_required=False,
        survey_rating=5,
        survey_comment="Synthetic demo survey comment one",
        sms_state="sent",
        created_at=_at(10, 42),
        ended_at=_at(10, 57),
    ),
    _DemoCall(
        index=2,
        language="ar",
        disposition="closed",
        subject="synthetic-demo-subject-0002",
        full_name="عميلة تجريبية اصطناعية",
        email="synthetic.demo.caller.two@example.invalid",
        phone_number="+971500000002",
        summary="متصلة: اقتباس اصطناعي موثق عن استفسار اصطناعي",
        sentiment="neutral",
        consent_question="Synthetic consent question two",
        consent_answer="نعم",
        consent_turn=1,
        review_required=False,
        survey_rating=3,
        survey_comment="تعليق اصطناعي على الاستبيان",
        # The delivery-failure example: the SMS leg failed, so the call requires review.
        sms_state="failed",
        created_at=_at(10, 37),
        ended_at=_at(10, 52),
    ),
    _DemoCall(
        index=3,
        language="ar",
        disposition="review_required",
        subject="synthetic-demo-subject-0003",
        full_name="Synthetic Demo Caller Three",
        email="synthetic.demo.caller.three@example.invalid",
        phone_number="+971500000003",
        summary="متصل: ملخص اصطناعي يتطلب مراجعة بشرية",
        sentiment=None,
        consent_question="Synthetic consent question three",
        consent_answer="نعم",
        consent_turn=2,
        # The second review path: the wrap-up itself flagged the call for review.
        review_required=True,
        survey_rating=4,
        survey_comment="Synthetic demo survey comment three",
        sms_state="sent",
        created_at=_at(10, 31),
        ended_at=_at(10, 46),
    ),
)

_DEMO_TICKETS: tuple[Ticket, ...] = (
    Ticket(
        ticket_id=_TICKET_IDS[0],
        subject="Synthetic password reset",
        description="Synthetic provider description for demo ticket one",
        state="open",
        sentiment="negative",
        work_notes="Synthetic baseline work note one",
    ),
    Ticket(
        ticket_id=_TICKET_IDS[1],
        subject="استفسار اصطناعي عن خدمة",
        description="Synthetic provider description for demo ticket two",
        state="open",
        sentiment="neutral",
        work_notes="Synthetic baseline work note two",
    ),
    Ticket(
        ticket_id=_TICKET_IDS[2],
        subject="Synthetic service request",
        description="Synthetic provider description for demo ticket three",
        state="new",
        sentiment=None,
        work_notes=None,
    ),
)


def demo_tickets() -> list[Ticket]:
    """The fixed synthetic tickets the demo gateway must hold, as fresh DTO copies."""

    return [ticket.model_copy(deep=True) for ticket in _DEMO_TICKETS]


def demo_servicenow_gateway() -> MockServiceNowGateway:
    """An in-memory ServiceNow mock preloaded with the matching synthetic demo tickets."""

    return MockServiceNowGateway(demo_tickets())


def _wrapup_result(spec: _DemoCall) -> WrapupResult:
    return WrapupResult(
        call_id=spec.call_id,
        disposition=spec.disposition,
        ticket_action="created",
        ticket_id=spec.ticket_id,
        review_required=spec.review_required,
        summary=CallSummary(
            language=spec.language,
            summary=spec.summary,
            disposition=spec.disposition,
            ticket_id=spec.ticket_id,
            sentiment=spec.sentiment,
        ),
        consent_evidence=ConsentEvidence(
            ticket_id=spec.ticket_id,
            question=spec.consent_question,
            answer=spec.consent_answer,
            turn_index=spec.consent_turn,
        ),
    )


def _notification_specs(spec: _DemoCall) -> tuple[dict[str, Any], ...]:
    """The genesys/email/SMS delivery rows; the demo's SMS leg can be the failure example."""

    delivered = spec.ended_at
    return (
        {
            "id": _fixed_uuid(5, spec.index),
            "channel": "genesys_disposition",
            "template_version": "wrapup-v1",
            "idempotency_key": f"genesys-disposition:{spec.call_id}",
            "delivery_state": "sent",
            "provider_reference": f"synthetic-demo-genesys-ref-{spec.index:04d}",
            "delivered_at": delivered,
        },
        {
            "id": _fixed_uuid(6, spec.index),
            "channel": "email",
            "template_version": "call-summary-email-v1",
            "idempotency_key": f"call-notification:{spec.call_id}:email",
            "delivery_state": "sent",
            "provider_reference": f"synthetic-demo-email-ref-{spec.index:04d}",
            "delivered_at": delivered,
        },
        {
            "id": _fixed_uuid(7, spec.index),
            "channel": "sms",
            "template_version": "call-summary-sms-v1",
            "idempotency_key": f"call-notification:{spec.call_id}:sms",
            "delivery_state": spec.sms_state,
            "provider_reference": (
                f"synthetic-demo-sms-ref-{spec.index:04d}"
                if spec.sms_state == "sent"
                else None
            ),
            "delivered_at": delivered if spec.sms_state == "sent" else None,
        },
    )


async def _verify_provider_state(servicenow: ServiceNowGateway) -> None:
    """Fail closed, value-free, unless the gateway holds the matching synthetic tickets."""

    for expected in _DEMO_TICKETS:
        try:
            actual = await servicenow.get_ticket(expected.ticket_id)
        except GatewayError:
            raise DemoSeedError("operator demo provider state is missing") from None
        if actual.subject != expected.subject or actual.state != expected.state:
            raise DemoSeedError("operator demo provider state is missing")


async def seed_operator_demo(
    session: AsyncSession, servicenow: ServiceNowGateway
) -> DemoSeedResult:
    """Seed the synthetic demo calls, idempotently, with fixed keys throughout.

    A run that finds every demo call already present changes nothing — no writes, no provider
    calls — and answers ``created=False``. Otherwise the provider tickets are verified first,
    then every row is inserted with ``ON CONFLICT DO NOTHING`` in one commit.
    """

    call_columns = metadata.tables["calls"].c
    existing = await session.execute(
        select(call_columns.id).where(call_columns.id.in_(DEMO_CALL_IDS))
    )
    if set(existing.scalars().all()) == set(DEMO_CALL_IDS):
        return DemoSeedResult(call_ids=list(DEMO_CALL_IDS), created=False)

    await _verify_provider_state(servicenow)

    created = False
    try:
        for spec in _DEMO_CALLS:
            wrapup = _wrapup_result(spec)
            result_json = wrapup.model_dump(mode="json")
            evidence_json = (
                wrapup.consent_evidence.model_dump(mode="json")
                if wrapup.consent_evidence is not None
                else None
            )
            inserted = cast(
                CursorResult[Any],
                await session.execute(
                    insert(Call)
                    .values(
                        id=spec.call_id,
                        genesys_conversation_id=(
                            f"synthetic-demo-conversation-{spec.index:04d}"
                        ),
                        mistral_session_id=f"synthetic-demo-session-{spec.index:04d}",
                        language=spec.language,
                        state="ended",
                        disposition=spec.disposition,
                        created_at=spec.created_at,
                        updated_at=spec.ended_at,
                        ended_at=spec.ended_at,
                    )
                    .on_conflict_do_nothing()
                ),
            )
            created = created or inserted.rowcount == 1
            await session.execute(
                insert(CallIdentity)
                .values(
                    id=_fixed_uuid(1, spec.index),
                    call_id=spec.call_id,
                    subject=spec.subject,
                    full_name=spec.full_name,
                    email=spec.email,
                    phone_number=spec.phone_number,
                    authenticated_at=spec.created_at,
                    created_at=spec.created_at,
                    updated_at=spec.ended_at,
                )
                .on_conflict_do_nothing()
            )
            await session.execute(
                insert(WrapupOutbox)
                .values(
                    id=_fixed_uuid(2, spec.index),
                    call_id=spec.call_id,
                    session_id=f"synthetic-demo-outbox-session-{spec.index:04d}",
                    event="call_ended",
                    payload_hash=_payload_hash(f"outbox-{spec.index:04d}"),
                    execution_id=f"synthetic-demo-execution-{spec.index:04d}",
                    state="completed",
                    attempts=1,
                    result=result_json,
                    created_at=spec.created_at,
                    updated_at=spec.ended_at,
                    started_at=spec.created_at,
                    completed_at=spec.ended_at,
                )
                .on_conflict_do_nothing()
            )
            await session.execute(
                insert(TicketAction)
                .values(
                    id=_fixed_uuid(3, spec.index),
                    call_id=spec.call_id,
                    ticket_id=spec.ticket_id,
                    action_type="created",
                    consent_evidence=evidence_json,
                    result=result_json,
                    idempotency_key=f"wrapup:{spec.call_id}",
                    status="completed",
                    attempts=0,
                    created_at=spec.created_at,
                    updated_at=spec.ended_at,
                    completed_at=spec.ended_at,
                )
                .on_conflict_do_nothing()
            )
            for notification in _notification_specs(spec):
                await session.execute(
                    insert(Notification)
                    .values(
                        **notification,
                        call_id=spec.call_id,
                        created_at=spec.created_at,
                        updated_at=spec.ended_at,
                    )
                    .on_conflict_do_nothing()
                )
            await session.execute(
                insert(SurveyResponseRow)
                .values(
                    id=_fixed_uuid(8, spec.index),
                    call_id=spec.call_id,
                    rating=spec.survey_rating,
                    comment=spec.survey_comment,
                    submitted_at=spec.ended_at,
                )
                .on_conflict_do_nothing()
            )
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        raise DemoSeedError("operator demo seed failed") from None
    return DemoSeedResult(call_ids=list(DEMO_CALL_IDS), created=created)


if __name__ == "__main__":
    # Process entry point, executed by `python -m dda_call_center.operator.demo` and never by
    # pytest; .coveragerc excludes __main__ guards from the coverage measurement. The database
    # comes from DATABASE_URL (env.db), loopback-only in this workspace.
    import asyncio

    from db import create_engine
    from env.db import env as db_env

    async def _run() -> DemoSeedResult:
        engine = create_engine(db_env.async_database_url, poolclass=NullPool)
        try:
            factory = async_sessionmaker(
                engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
            )
            async with factory() as session:
                return await seed_operator_demo(session, demo_servicenow_gateway())
        finally:
            await engine.dispose()

    _result = asyncio.run(_run())
    print(f"operator demo seed: created={str(_result.created).lower()}")
    for _call_id in _result.call_ids:
        print(f"  {_call_id}")
