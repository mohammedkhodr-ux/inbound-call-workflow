from datetime import datetime
from typing import Any, Self
from uuid import UUID

from env.dda_call_center import require_absolute_uri
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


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


class AcceptedWebhook(DTO):
    """The fast webhook acknowledgement; wrap-up runs outside the request path."""

    status: str = Field(default="accepted", min_length=1)
    duplicate: bool = False
    call_id: UUID | None = None
    disposition: str = Field(default="pending", min_length=1)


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
    work_notes: str | None = None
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


class SummaryEvidence(DTO):
    """An exact quote selected from one transcript turn by a structured model."""

    turn_index: int = Field(ge=0)
    quote: str = Field(min_length=1, max_length=4000)


class CallSummaryPrediction(DTO):
    """Structured model output; prose and outcomes are deliberately not model-controlled."""

    ticket_id: str | None = Field(default=None, min_length=1)
    evidence: list[SummaryEvidence] = Field(min_length=1, max_length=12)


class NotificationDispatch(DTO):
    """Task 10's notification boundary. Task 9 returns this but never sends it."""

    call_id: UUID
    summary: CallSummary
    disposition: str = Field(min_length=1)


class WrapupInput(DTO):
    """Durable workflow input. A null transcript triggers Mistral session retrieval."""

    call_id: UUID
    transcript: list[TranscriptTurn] | None = None


class WrapupResult(DTO):
    """Final call disposition returned to Genesys and persisted for retry idempotency."""

    call_id: UUID
    disposition: str = Field(min_length=1)
    ticket_action: str | None = Field(default=None, min_length=1)
    ticket_id: str | None = Field(default=None, min_length=1)
    review_required: bool = False
    summary: CallSummary | None = None
    consent_evidence: ConsentEvidence | None = None
    notification_dispatch: NotificationDispatch | None = None
    reason: str | None = Field(default=None, min_length=1)


class WorkflowExecution(DTO):
    """The subset of a durable execution needed for crash reconciliation."""

    execution_id: str = Field(min_length=1)
    status: str = Field(min_length=1)
    result: dict[str, Any] | None = None


class ReconcileResult(DTO):
    state: str = Field(min_length=1)
    call_id: UUID | None = None
    execution_id: str | None = Field(default=None, min_length=1)
    disposition: str | None = Field(default=None, min_length=1)
    provider_reference: str | None = Field(default=None, min_length=1)


class WrapupOutboxClaim(DTO):
    """A leased outbox row. Only its SHA-256 lease-token hash is persisted."""

    id: UUID
    call_id: UUID
    session_id: str = Field(min_length=1)
    event: str = Field(min_length=1)
    payload_hash: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    state: str = Field(min_length=1)
    lease_token: str = Field(min_length=1, repr=False)
    lease_expires_at: datetime
    attempts: int = Field(ge=0)
    result: WrapupResult | None = None


class GenesysDisposition(DTO):
    conversation_id: str = Field(min_length=1)
    disposition: str = Field(min_length=1)
    correlation_key: str | None = Field(default=None, min_length=1)
    provider_reference: str | None = Field(default=None, min_length=1)
    note: str | None = None


class TicketIntent(DTO):
    """Pending/completed/failed ServiceNow write intent and its reconciliation baseline."""

    idempotency_key: str = Field(min_length=1)
    call_id: UUID
    ticket_id: str = Field(min_length=1)
    action_type: str = Field(min_length=1)
    expected_state: str = Field(min_length=1)
    expected_work_notes: str | None = None
    status: str = Field(default="pending", min_length=1)
    reason: str | None = None
    consent_evidence: ConsentEvidence | None = None
    result: dict[str, Any] | None = None
    provider_reference: str | None = Field(default=None, min_length=1)
    attempts: int = Field(default=0, ge=0)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_attempt_at: datetime | None = None
    completed_at: datetime | None = None


class NotificationRecord(DTO):
    call_id: UUID
    channel: str = Field(min_length=1)
    template_version: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    delivery_state: str = Field(min_length=1)
    provider_reference: str | None = Field(default=None, min_length=1)
    created_at: datetime
    updated_at: datetime
    delivered_at: datetime | None = None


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


class OIDCStateRecord(DTO):
    """The persisted form of one authorization attempt (spec section 4 data model).

    Only the state's SHA-256 hash is stored, never the raw state. The redirect URI must be the
    absolute registered callback URL; relative values are invalid.
    """

    call_id: UUID
    state_hash: str = Field(pattern="^[0-9a-f]{64}$", repr=False)
    nonce: str = Field(min_length=1, repr=False)
    code_verifier: str = Field(min_length=43, max_length=128, repr=False)
    redirect_uri: str = Field(min_length=1)
    expires_at: datetime

    @field_validator("redirect_uri")
    @classmethod
    def _redirect_uri_is_absolute(cls, value: str) -> str:
        return require_absolute_uri(value)

    @field_validator("expires_at")
    @classmethod
    def _expiry_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        return value


class OIDCStateClaim(DTO):
    """A short-lived atomic claim on one state row, held while the code exchange runs.

    Only the claim token's hash is persisted; the raw token never leaves this DTO's holder.
    """

    claim_token: str = Field(min_length=1, repr=False)
    call_id: UUID
    nonce: str = Field(min_length=1, repr=False)
    code_verifier: str = Field(min_length=43, max_length=128, repr=False)
    redirect_uri: str = Field(min_length=1)


class OIDCTokenResult(DTO):
    """The raw token-endpoint payload. Untrusted until `validate_identity` validates the ID token."""

    id_token: str = Field(min_length=1, repr=False)
    access_token: str | None = Field(default=None, repr=False)
    userinfo: dict[str, Any] | None = Field(default=None, repr=False)


class OIDCIdentityExpectation(DTO):
    """What a validated ID token must match: issuer, audience, and the stored nonce."""

    issuer: str = Field(min_length=1)
    audience: str = Field(min_length=1)
    nonce: str = Field(min_length=1, repr=False)
