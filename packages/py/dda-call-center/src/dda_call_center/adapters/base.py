"""Protocols isolating every external system behind an interface.

Services depend on these protocols, never on a concrete transport, so local tests and evaluations
run entirely against the configurable mocks in `dda_call_center.adapters.mocks`. All methods are
async because the production implementations perform network I/O; the mocks are pure in-memory and
open no connections.
"""

from typing import Protocol, runtime_checkable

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


class GatewayError(RuntimeError):
    """An external gateway call failed; the message carries no credential values."""


class GatewayTimeoutError(GatewayError):
    """The external gateway did not respond within the configured timeout."""


class GatewayResponseError(GatewayError):
    """The external gateway answered with a failure response or an unknown record."""


class GatewayStateError(GatewayResponseError):
    """The record's current state no longer matches the expected state; no write was applied."""


@runtime_checkable
class UaePassGateway(Protocol):
    """UAEPASS OIDC token exchange and ID-token validation.

    `exchange_code` returns the raw token payload; `validate_identity` validates the ID token's
    signature, issuer, audience, expiry, and the stored nonce with an established JWT/JWKS library
    before any profile field is trusted. Any userinfo used must carry a `sub` matching the
    validated ID token.
    """

    async def exchange_code(
        self, code: str, verifier: str, redirect_uri: str
    ) -> OIDCTokenResult:
        """Exchange an authorization code, stored PKCE verifier, and registered redirect URI."""
        ...

    async def validate_identity(
        self, token: OIDCTokenResult, expected: OIDCIdentityExpectation
    ) -> VerifiedIdentity:
        """Validate the ID token and return the verified identity; failures are value-free."""
        ...


@runtime_checkable
class ServiceNowGateway(Protocol):
    """ServiceNow ticket reads and guarded ticket actions."""

    async def list_tickets(self, subject: str) -> list[Ticket]:
        """List the tickets belonging to the verified caller subject."""
        ...

    async def get_ticket(self, ticket_id: str) -> Ticket:
        """Fetch one ticket by its ServiceNow identifier."""
        ...

    async def create_ticket(self, request: TicketCreate) -> Ticket:
        """Create a ticket for the verified caller."""
        ...

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        """Apply a field update to an existing ticket."""
        ...

    async def escalate_ticket(self, ticket_id: str, reason: str) -> Ticket:
        """Escalate a ticket for human handling, recording the reason."""
        ...

    async def close_ticket(
        self, ticket_id: str, notes: str, expected_state: str
    ) -> Ticket:
        """Close a ticket only if its current state still matches `expected_state`."""
        ...


@runtime_checkable
class NotificationGateway(Protocol):
    """Email and SMS delivery through the DDA notification providers."""

    async def send_email(
        self, message: EmailMessage, idempotency_key: str
    ) -> DeliveryResult:
        """Send an email; retries reuse the same idempotency key."""
        ...

    async def send_sms(
        self, message: SmsMessage, idempotency_key: str
    ) -> DeliveryResult:
        """Send an SMS; retries reuse the same idempotency key."""
        ...


@runtime_checkable
class GenesysGateway(Protocol):
    """Genesys disposition re-read and delivery through an injectable transport."""

    async def get_disposition(self, conversation_id: str) -> GenesysDisposition | None:
        """Return the currently recorded disposition, if any."""
        ...

    async def send_disposition(
        self, disposition: GenesysDisposition, idempotency_key: str
    ) -> DeliveryResult:
        """Deliver with a stable key; callers re-read before every retry."""
        ...


@runtime_checkable
class MistralGateway(Protocol):
    """Mistral voice-session data such as final call transcripts."""

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        """Return the final transcript turns for a Mistral voice session."""
        ...
