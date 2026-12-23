import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _timestamp(*, onupdate: bool = False) -> Column[datetime]:
    return Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=_utcnow if onupdate else None,
    )


class Call(SQLModel, table=True):
    __tablename__ = "calls"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    genesys_conversation_id: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True)
    )
    mistral_session_id: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True, unique=True)
    )
    language: str = Field(sa_column=Column(String(16), nullable=False))
    state: str = Field(default="inbound", sa_column=Column(String(32), nullable=False))
    disposition: str | None = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=_timestamp(onupdate=True)
    )
    ended_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class CallIdentity(SQLModel, table=True):
    __tablename__ = "call_identities"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        )
    )
    subject: str = Field(sa_column=Column(String(255), nullable=False))
    full_name: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    email: str | None = Field(
        default=None, sa_column=Column(String(320), nullable=True)
    )
    phone_number: str | None = Field(
        default=None, sa_column=Column(String(32), nullable=True)
    )
    authenticated_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=_timestamp(onupdate=True)
    )


class OIDCState(SQLModel, table=True):
    """One UAEPASS authorization attempt, shared across workers (spec section 4).

    Only the state's and claim token's SHA-256 hashes are persisted, never the raw values.
    Consumption happens through atomic claim/finalize/release: `claim_valid` sets the claim fields
    with a conditional UPDATE, `finalize` consumes the row and inserts the identity in one
    transaction, and `release` clears the claim for retries. The partial unique index allows one
    active (unconsumed) state per call.
    """

    __tablename__ = "oidc_states"
    __table_args__ = (
        Index(
            "uq_oidc_states_active_call",
            "call_id",
            unique=True,
            postgresql_where=text("consumed_at IS NULL"),
        ),
    )

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
        )
    )
    state_hash: str = Field(sa_column=Column(String(64), nullable=False, unique=True))
    nonce: str = Field(sa_column=Column(String(255), nullable=False))
    code_verifier: str = Field(sa_column=Column(String(128), nullable=False))
    redirect_uri: str = Field(sa_column=Column(String(2048), nullable=False))
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    claim_token_hash: str | None = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    claim_expires_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    consumed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())


class CallContextToken(SQLModel, table=True):
    __tablename__ = "call_context_tokens"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    token_hash: str = Field(sa_column=Column(String(64), nullable=False, unique=True))
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
        )
    )
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    consumed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())


class CallSession(SQLModel, table=True):
    __tablename__ = "call_sessions"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    session_id_hash: str = Field(
        sa_column=Column(String(64), nullable=False, unique=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
        )
    )
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    allowed_actions: list[str] = Field(
        default_factory=list, sa_column=Column(JSONB, nullable=False)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())


class TicketAction(SQLModel, table=True):
    __tablename__ = "ticket_actions"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
        )
    )
    ticket_id: str = Field(sa_column=Column(String(255), nullable=False))
    action_type: str = Field(sa_column=Column(String(64), nullable=False))
    expected_state: str | None = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    expected_work_notes: str | None = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    reason: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    consent_evidence: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    result: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    idempotency_key: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True)
    )
    status: str = Field(
        default="pending",
        sa_column=Column(
            String(32), nullable=False, server_default="completed"
        ),
    )
    provider_reference: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    attempts: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=_timestamp(onupdate=True)
    )
    last_attempt_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    completed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class Notification(SQLModel, table=True):
    __tablename__ = "notifications"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
        )
    )
    channel: str = Field(sa_column=Column(String(32), nullable=False))
    template_version: str = Field(sa_column=Column(String(64), nullable=False))
    idempotency_key: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True)
    )
    delivery_state: str = Field(sa_column=Column(String(32), nullable=False))
    provider_reference: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=_timestamp(onupdate=True)
    )
    delivered_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class SurveyResponse(SQLModel, table=True):
    __tablename__ = "survey_responses"
    __table_args__ = (
        CheckConstraint(
            "rating >= 1 AND rating <= 5", name="ck_survey_responses_rating"
        ),
    )

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        )
    )
    rating: int = Field(sa_column=Column(Integer, nullable=False))
    comment: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    submitted_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())


class WebhookEvent(SQLModel, table=True):
    __tablename__ = "webhook_events"
    __table_args__ = (
        CheckConstraint(
            "(event_id IS NOT NULL AND session_id IS NULL) "
            "OR (event_id IS NULL AND session_id IS NOT NULL)",
            name="ck_webhook_events_one_identity",
        ),
        Index(
            "uq_webhook_events_provider_event_id",
            "provider",
            "event_id",
            unique=True,
            postgresql_where=text("event_id IS NOT NULL"),
        ),
        Index(
            "uq_webhook_events_provider_session_event",
            "provider",
            "session_id",
            "event",
            unique=True,
            postgresql_where=text("session_id IS NOT NULL"),
        ),
    )

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    provider: str = Field(sa_column=Column(String(64), nullable=False))
    event: str = Field(sa_column=Column(String(128), nullable=False))
    event_id: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    session_id: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    payload_hash: str = Field(sa_column=Column(String(128), nullable=False))
    processing_state: str = Field(
        default="received",
        sa_column=Column(String(32), nullable=False, server_default="received"),
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    processed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class WrapupOutbox(SQLModel, table=True):
    __tablename__ = "wrapup_outbox"
    __table_args__ = (
        Index("ix_wrapup_outbox_claimable", "state", "lease_expires_at"),
    )

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    call_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        )
    )
    session_id: str = Field(sa_column=Column(String(255), nullable=False))
    event: str = Field(sa_column=Column(String(128), nullable=False))
    payload_hash: str = Field(sa_column=Column(String(128), nullable=False))
    execution_id: str = Field(
        sa_column=Column(String(255), nullable=False, unique=True)
    )
    state: str = Field(default="pending", sa_column=Column(String(32), nullable=False))
    lease_token_hash: str | None = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    lease_expires_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    attempts: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    result: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    failure_reason: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=_timestamp(onupdate=True)
    )
    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    completed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
