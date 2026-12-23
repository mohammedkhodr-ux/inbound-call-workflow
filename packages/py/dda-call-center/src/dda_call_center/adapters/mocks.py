"""Configurable in-memory mocks of the external gateway protocols.

Each mock records every externally observable request, returns synthetic results built from the
shared Task 2 DTOs, and can inject timeout or failure responses through its public `error`
attribute. Mocks perform no network I/O: they hold only in-memory state, so adapter tests never
reach a real external system.
"""

from collections.abc import Iterable

from dda_call_center.adapters.base import (
    GatewayError,
    GatewayResponseError,
    GatewayStateError,
)
from dda_call_center.models import (
    DeliveryResult,
    EmailMessage,
    GenesysDisposition,
    OIDCIdentityExpectation,
    OIDCTokenResult,
    SmsMessage,
    Ticket,
    TicketCreate,
    TicketUpdate,
    TranscriptTurn,
    VerifiedIdentity,
)


class MockUaePassGateway:
    """Records code exchanges and identity validations; returns configured synthetic results.

    `error` fails the exchange (provider/transport failure) and `validation_error` fails the ID
    token validation, so tests can prove the claim is released and the callback retryable.
    """

    def __init__(
        self,
        identity: VerifiedIdentity,
        token: OIDCTokenResult | None = None,
        error: GatewayError | None = None,
        validation_error: GatewayError | None = None,
    ) -> None:
        self._identity = identity
        self._token = token or OIDCTokenResult(id_token="synthetic-id-token")
        self.error = error
        self.validation_error = validation_error
        self.exchange_calls: list[tuple[str, str, str]] = []
        self.validate_calls: list[tuple[OIDCTokenResult, OIDCIdentityExpectation]] = []

    async def exchange_code(
        self, code: str, verifier: str, redirect_uri: str
    ) -> OIDCTokenResult:
        self.exchange_calls.append((code, verifier, redirect_uri))
        if self.error is not None:
            raise self.error
        return self._token

    async def validate_identity(
        self, token: OIDCTokenResult, expected: OIDCIdentityExpectation
    ) -> VerifiedIdentity:
        self.validate_calls.append((token, expected))
        if self.validation_error is not None:
            raise self.validation_error
        return self._identity


class MockServiceNowGateway:
    """In-memory ticket table with synthetic ids and guarded closure semantics.

    `close_ticket` mirrors the production guard: it fails when the ticket's current state no longer
    matches `expected_state`, so tests can prove stale closures leave the ticket open.

    `owner_subject` scopes the preloaded tickets to one verified subject, mirroring the production
    adapter's verified-subject query: `list_tickets` then returns them only for that subject.
    Without it, preloaded tickets are unscoped and visible to every subject, which keeps the
    original synthetic-table behavior. Created tickets are owned by their `caller_subject`.
    """

    def __init__(
        self,
        tickets: Iterable[Ticket] = (),
        error: GatewayError | None = None,
        owner_subject: str | None = None,
    ) -> None:
        self._tickets: dict[str, Ticket] = {ticket.ticket_id: ticket for ticket in tickets}
        self._owners: dict[str, str | None] = {
            ticket.ticket_id: owner_subject for ticket in tickets
        }
        self.error = error
        self.list_calls: list[str] = []
        self.get_calls: list[str] = []
        self.create_calls: list[TicketCreate] = []
        self.update_calls: list[tuple[str, TicketUpdate]] = []
        self.escalate_calls: list[tuple[str, str]] = []
        self.close_calls: list[tuple[str, str, str]] = []
        self._created_count = 0

    def _raise_if_configured(self) -> None:
        if self.error is not None:
            raise self.error

    def _require(self, ticket_id: str) -> Ticket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise GatewayResponseError(f"unknown synthetic ticket: {ticket_id}")
        return ticket

    async def list_tickets(self, subject: str) -> list[Ticket]:
        self.list_calls.append(subject)
        self._raise_if_configured()
        return [
            ticket
            for ticket in self._tickets.values()
            if self._owners.get(ticket.ticket_id) in (None, subject)
        ]

    async def get_ticket(self, ticket_id: str) -> Ticket:
        self.get_calls.append(ticket_id)
        self._raise_if_configured()
        return self._require(ticket_id)

    async def create_ticket(self, request: TicketCreate) -> Ticket:
        self.create_calls.append(request)
        self._raise_if_configured()
        self._created_count += 1
        ticket = Ticket(
            ticket_id=f"SYNTH{self._created_count:07d}",
            subject=request.subject,
            description=request.description,
            state="new",
        )
        self._tickets[ticket.ticket_id] = ticket
        self._owners[ticket.ticket_id] = request.caller_subject
        return ticket

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        self.update_calls.append((ticket_id, request))
        self._raise_if_configured()
        current = self._require(ticket_id)
        changes = request.model_dump(exclude_none=True)
        updated = current.model_copy(update=changes)
        self._tickets[ticket_id] = updated
        return updated

    async def escalate_ticket(self, ticket_id: str, reason: str) -> Ticket:
        self.escalate_calls.append((ticket_id, reason))
        self._raise_if_configured()
        current = self._require(ticket_id)
        updated = current.model_copy(update={"work_notes": reason})
        self._tickets[ticket_id] = updated
        return updated

    async def close_ticket(self, ticket_id: str, notes: str, expected_state: str) -> Ticket:
        self.close_calls.append((ticket_id, notes, expected_state))
        self._raise_if_configured()
        current = self._require(ticket_id)
        if current.state != expected_state:
            raise GatewayStateError(
                f"synthetic ticket {ticket_id} is in state {current.state!r}, "
                f"not the expected {expected_state!r}"
            )
        closed = current.model_copy(update={"state": "closed", "work_notes": notes})
        self._tickets[ticket_id] = closed
        return closed


class MockNotificationGateway:
    """Records email/SMS sends and returns synthetic delivery results.

    Set `delivery_state` to a failure value (for example `"failed"`) to simulate a provider that
    answers with a failed delivery, or set `error` to simulate a timeout or transport failure.
    """

    def __init__(
        self,
        error: GatewayError | None = None,
        delivery_state: str = "sent",
    ) -> None:
        self.error = error
        self.delivery_state = delivery_state
        self.email_calls: list[tuple[EmailMessage, str]] = []
        self.sms_calls: list[tuple[SmsMessage, str]] = []
        self._reference_count = 0

    def _next_result(self, channel: str, idempotency_key: str) -> DeliveryResult:
        self._reference_count += 1
        return DeliveryResult(
            channel=channel,
            idempotency_key=idempotency_key,
            state=self.delivery_state,
            provider_reference=f"synthetic-{channel}-{self._reference_count}",
        )

    async def send_email(self, message: EmailMessage, idempotency_key: str) -> DeliveryResult:
        self.email_calls.append((message, idempotency_key))
        if self.error is not None:
            raise self.error
        return self._next_result("email", idempotency_key)

    async def send_sms(self, message: SmsMessage, idempotency_key: str) -> DeliveryResult:
        self.sms_calls.append((message, idempotency_key))
        if self.error is not None:
            raise self.error
        return self._next_result("sms", idempotency_key)


class MockGenesysGateway:
    """In-memory Genesys disposition provider with re-read and failure injection."""

    def __init__(self, error: GatewayError | None = None) -> None:
        self.error = error
        self.current: dict[str, GenesysDisposition] = {}
        self.send_calls: list[tuple[GenesysDisposition, str]] = []
        self.get_calls: list[str] = []
        self._reference_count = 0

    async def get_disposition(self, conversation_id: str) -> GenesysDisposition | None:
        self.get_calls.append(conversation_id)
        if self.error is not None:
            raise self.error
        return self.current.get(conversation_id)

    async def send_disposition(
        self, disposition: GenesysDisposition, idempotency_key: str
    ) -> DeliveryResult:
        self.send_calls.append((disposition, idempotency_key))
        if self.error is not None:
            raise self.error
        self._reference_count += 1
        reference = f"synthetic-genesys-{self._reference_count}"
        stored = disposition.model_copy(update={"provider_reference": reference})
        self.current[disposition.conversation_id] = stored
        return DeliveryResult(
            channel="genesys_disposition",
            idempotency_key=idempotency_key,
            state="sent",
            provider_reference=reference,
        )


class MockMistralGateway:
    """Records transcript requests and returns a configured synthetic transcript."""

    def __init__(
        self,
        transcript: Iterable[TranscriptTurn] = (),
        error: GatewayError | None = None,
    ) -> None:
        self._transcript = list(transcript)
        self.error = error
        self.transcript_calls: list[str] = []

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        self.transcript_calls.append(session_id)
        if self.error is not None:
            raise self.error
        return list(self._transcript)
