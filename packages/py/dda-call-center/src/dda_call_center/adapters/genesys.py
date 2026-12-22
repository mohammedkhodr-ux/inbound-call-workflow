"""Genesys inbound boundary: signature verification and call-event parsing (plan task 5).

Intake is inbound only, so this adapter performs no outbound transport: it verifies the raw-body
HMAC with the configured client secret and parses the signed call event. The secret comes from the
environment through `GenesysAdapter.from_settings`; tests build it with a synthetic secret.
"""

from dda_call_center.models import DTO
from dda_call_center.security import verify_hmac_sha256
from env.dda_call_center import Settings
from pydantic import Field

GENESYS_SIGNATURE_HEADER = "x-genesys-signature"


class GenesysConfigurationError(ValueError):
    """The Genesys intake is not configured. The message carries no credential values."""


class GenesysCallEvent(DTO):
    """The signed call event Genesys delivers: conversation, ANI, and language.

    The ANI only addresses the authentication SMS; it never proves identity (spec section 6).
    """

    conversation_id: str = Field(min_length=1, max_length=255)
    ani: str = Field(min_length=1, max_length=32)
    language: str = Field(min_length=1, max_length=16)


class GenesysAdapter:
    """Verifies Genesys webhook signatures and parses call events."""

    def __init__(self, client_secret: str) -> None:
        if not client_secret:
            raise GenesysConfigurationError("Genesys intake is not configured")
        self._client_secret = client_secret

    @classmethod
    def from_settings(cls, settings: Settings) -> "GenesysAdapter":
        secret = settings.genesys_client_secret
        if secret is None:
            raise GenesysConfigurationError("Genesys intake is not configured")
        return cls(secret.get_secret_value())

    def verify_signature(self, raw_body: bytes, signature_header: str) -> bool:
        """Verify the `sha256=<hex>` HMAC against the unmodified request body."""

        return verify_hmac_sha256(raw_body, self._client_secret, signature_header)

    def parse_call_event(self, raw_body: bytes) -> GenesysCallEvent:
        """Parse the signed body; malformed payloads raise ValueError (pydantic ValidationError)."""

        return GenesysCallEvent.model_validate_json(raw_body)
