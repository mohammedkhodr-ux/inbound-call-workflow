"""Genesys signed intake and durable disposition delivery (Tasks 5 and 9).

Intake verifies the raw-body HMAC and parses the signed call event. Disposition delivery uses an
injectable transport and always exposes provider re-read before retry; no credential values or
provider payloads appear in adapter errors.
"""

from collections.abc import Mapping
from typing import Any, Protocol

from dda_call_center.adapters.base import GatewayError, GatewayResponseError
from dda_call_center.models import DeliveryResult, DTO, GenesysDisposition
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


class GenesysDispositionTransport(Protocol):
    """Injectable real Genesys transport; tests supply synthetic mappings only."""

    async def get_disposition(
        self, conversation_id: str
    ) -> Mapping[str, Any] | None: ...

    async def send_disposition(
        self, disposition: GenesysDisposition, idempotency_key: str
    ) -> Mapping[str, Any]: ...


class GenesysAdapter:
    """Verifies intake and maps disposition delivery through an injected transport."""

    def __init__(
        self,
        client_secret: str,
        *,
        transport: GenesysDispositionTransport | None = None,
    ) -> None:
        if not client_secret:
            raise GenesysConfigurationError("Genesys intake is not configured")
        self._client_secret = client_secret
        self._transport = transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: GenesysDispositionTransport | None = None,
    ) -> "GenesysAdapter":
        secret = settings.genesys_client_secret
        if secret is None:
            raise GenesysConfigurationError("Genesys intake is not configured")
        return cls(secret.get_secret_value(), transport=transport)

    def verify_signature(self, raw_body: bytes, signature_header: str) -> bool:
        """Verify the `sha256=<hex>` HMAC against the unmodified request body."""

        return verify_hmac_sha256(raw_body, self._client_secret, signature_header)

    def parse_call_event(self, raw_body: bytes) -> GenesysCallEvent:
        """Parse the signed body; malformed payloads raise ValueError (pydantic ValidationError)."""

        return GenesysCallEvent.model_validate_json(raw_body)

    def _disposition_transport(self) -> GenesysDispositionTransport:
        if self._transport is None:
            raise GenesysConfigurationError(
                "Genesys disposition delivery is not configured"
            )
        return self._transport

    async def get_disposition(self, conversation_id: str) -> GenesysDisposition | None:
        try:
            payload = await self._disposition_transport().get_disposition(conversation_id)
        except GatewayError:
            raise
        except GenesysConfigurationError:
            raise
        except Exception:
            raise GatewayResponseError("Genesys disposition read failed") from None
        if payload is None:
            return None
        try:
            return GenesysDisposition.model_validate(payload)
        except ValueError:
            raise GatewayResponseError(
                "Genesys returned an unexpected disposition"
            ) from None

    async def send_disposition(
        self, disposition: GenesysDisposition, idempotency_key: str
    ) -> DeliveryResult:
        try:
            payload = await self._disposition_transport().send_disposition(
                disposition, idempotency_key
            )
        except GatewayError:
            raise
        except GenesysConfigurationError:
            raise
        except Exception:
            raise GatewayResponseError("Genesys disposition delivery failed") from None
        state = payload.get("state", "sent")
        reference = payload.get("provider_reference")
        if not isinstance(state, str) or not state:
            raise GatewayResponseError("Genesys returned an unexpected delivery result")
        if reference is not None and not isinstance(reference, str):
            raise GatewayResponseError("Genesys returned an unexpected delivery result")
        return DeliveryResult(
            channel="genesys_disposition",
            idempotency_key=idempotency_key,
            state=state,
            provider_reference=reference,
        )
