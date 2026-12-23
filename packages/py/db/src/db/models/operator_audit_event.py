import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, String, Text, Uuid, func
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _timestamp() -> Column[datetime]:
    return Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OperatorAuditEvent(SQLModel, table=True):
    __tablename__ = "operator_audit_events"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    operator_id: str = Field(sa_column=Column(String(255), nullable=False))
    action: str = Field(sa_column=Column(String(32), nullable=False))
    call_id: uuid.UUID = Field(sa_column=Column(Uuid, nullable=False))
    ticket_id: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    reason: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    idempotency_key: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True, unique=True)
    )
    status: str = Field(sa_column=Column(String(32), nullable=False))
    provider_reference: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
