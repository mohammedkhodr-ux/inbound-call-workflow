from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DTO(BaseModel):
    model_config = ConfigDict(frozen=True)


class CallCreate(DTO):
    genesys_conversation_id: str = Field(min_length=1)
    language: str = Field(min_length=1)
    mistral_session_id: str | None = Field(default=None, min_length=1)
    state: str = Field(default="inbound", min_length=1)
    disposition: str | None = Field(default=None, min_length=1)


class CallRecord(CallCreate):
    id: UUID
    created_at: datetime
    updated_at: datetime
    ended_at: datetime | None = None


class WebhookEventCreate(DTO):
    provider: str = Field(min_length=1)
    event: str = Field(min_length=1)
    event_id: str | None = Field(default=None, min_length=1)
    session_id: str | None = Field(default=None, min_length=1)
    payload_hash: str = Field(min_length=1)
    processing_state: str = Field(default="received", min_length=1)

    @model_validator(mode="after")
    def require_one_event_identity(self) -> Self:
        if (self.event_id is None) == (self.session_id is None):
            raise ValueError("exactly one of event_id or session_id is required")
        return self


class VerifiedIdentity(DTO):
    subject: str = Field(min_length=1)
    full_name: str | None = Field(default=None, min_length=1)
    email: str | None = Field(default=None, min_length=1)
    phone_number: str | None = Field(default=None, min_length=1)
    authenticated_at: datetime | None = None


class Ticket(DTO):
    ticket_id: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    description: str
    state: str = Field(min_length=1)
    sentiment: str | None = Field(default=None, min_length=1)
    updated_at: datetime | None = None


class TicketCreate(DTO):
    caller_subject: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    description: str


class TicketUpdate(DTO):
    subject: str | None = Field(default=None, min_length=1)
    description: str | None = None
    state: str | None = Field(default=None, min_length=1)
    work_notes: str | None = None


class CallSession(DTO):
    call_id: UUID
    session_id: str = Field(min_length=1)
    expires_at: datetime
    allowed_actions: tuple[str, ...]


class CallSummary(DTO):
    language: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    disposition: str = Field(min_length=1)
    ticket_id: str | None = Field(default=None, min_length=1)
    sentiment: str | None = Field(default=None, min_length=1)


class ConsentEvidence(DTO):
    ticket_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    turn_index: int = Field(ge=0)


class TranscriptTurn(DTO):
    speaker: str = Field(min_length=1)
    text: str
    timestamp: datetime | None = None


class DeliveryResult(DTO):
    channel: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    state: str = Field(min_length=1)
    provider_reference: str | None = Field(default=None, min_length=1)


class EmailMessage(DTO):
    to: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    body: str
    language: str = Field(min_length=1)


class SmsMessage(DTO):
    to: str = Field(min_length=1)
    body: str
    language: str = Field(min_length=1)
