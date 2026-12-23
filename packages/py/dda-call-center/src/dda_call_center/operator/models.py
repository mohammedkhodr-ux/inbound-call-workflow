from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from dda_call_center.models import DTO, Ticket
from pydantic import Field, field_validator


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


class OperatorSessionRecord(DTO):
    id: UUID = Field(default_factory=uuid4)
    operator_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    session_token_hash: str = Field(pattern="^[0-9a-f]{64}$", repr=False)
    csrf_secret_hash: str = Field(pattern="^[0-9a-f]{64}$", repr=False)
    expires_at: datetime
    created_at: datetime = Field(default_factory=_utcnow)
    revoked_at: datetime | None = None

    @field_validator("expires_at", "created_at")
    @classmethod
    def _required_timestamps_are_aware(cls, value: datetime) -> datetime:
        return _aware(value)

    @field_validator("revoked_at")
    @classmethod
    def _revocation_is_aware(cls, value: datetime | None) -> datetime | None:
        return _aware(value) if value is not None else None


class OperatorActionResult(DTO):
    """Public outcome of one audited operator ticket action."""

    idempotency_key: str = Field(min_length=1)
    action: Literal["work_note", "escalation"]
    status: Literal["completed", "failed", "review"]
    ticket: Ticket | None


class OperatorAuditEvent(DTO):
    id: UUID = Field(default_factory=uuid4)
    operator_id: str = Field(min_length=1)
    action: Literal["contact_reveal", "work_note", "escalation"]
    call_id: UUID
    ticket_id: str | None = Field(default=None, min_length=1)
    reason: str | None = Field(default=None, min_length=1)
    idempotency_key: str | None = Field(default=None, min_length=1)
    status: Literal["pending", "completed", "failed", "review"]
    provider_reference: str | None = Field(default=None, min_length=1)
    created_at: datetime = Field(default_factory=_utcnow)

    @field_validator("created_at")
    @classmethod
    def _created_at_is_aware(cls, value: datetime) -> datetime:
        return _aware(value)
