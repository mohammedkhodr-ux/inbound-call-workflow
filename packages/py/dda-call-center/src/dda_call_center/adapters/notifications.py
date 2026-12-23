"""Environment-configured email/SMS notification adapter with injectable transports (Task 10).

`NotificationAdapter` implements the Task 4 `NotificationGateway` protocol. It reads the DDA
gateway credentials from the environment (`EMAIL_API_KEY`, `SMS_API_KEY` — spec section 5) and
performs every send through an injected transport, so local tests and evaluations run entirely
against synthetic transports and no real email or SMS system is ever reached.

Error classification drives the service's retry policy: `NotificationTransientError` (timeouts,
5xx, rate limits) is retryable with the same idempotency key, while `NotificationPermanentError`
(a permanent 4xx rejection) is never retried. Every error message is value-free: no credential,
address, or message content appears in it.

Integration prerequisite (spec sections 7 and 10): automated retry after an uncertain crash
requires a gateway that also implements `NotificationReadBack` — provider read-back by
idempotency key. The real email/SMS gateway specifications must confirm that read-back exists;
without it the service preserves the pending intent for human review instead of repeating a send
blindly (see `dda_call_center.services.notifications`).
"""

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from dda_call_center.adapters.base import GatewayError, GatewayResponseError
from dda_call_center.models import DeliveryResult, EmailMessage, SmsMessage
from env.dda_call_center import Settings


class NotificationConfigurationError(ValueError):
    """Notification delivery is not configured. The message carries no credential values."""


class NotificationTransientError(GatewayError):
    """A retryable provider failure (timeout, 5xx, rate limit); retry with the same key."""


class NotificationPermanentError(GatewayError):
    """A permanent provider rejection (4xx); never retry, record the failed channel."""


class EmailTransport(Protocol):
    """Injectable real email transport; tests supply synthetic payloads only."""

    async def send_email(
        self, message: EmailMessage, idempotency_key: str
    ) -> Mapping[str, Any]: ...


class SmsTransport(Protocol):
    """Injectable real SMS transport; tests supply synthetic payloads only."""

    async def send_sms(
        self, message: SmsMessage, idempotency_key: str
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class NotificationReadBack(Protocol):
    """Optional provider read-back used to reconcile an uncertain delivery before any retry.

    A gateway implements this only when the provider can answer, by idempotency key, whether a
    previous send was recorded and how it ended. `None` means the provider proves no such
    delivery exists; a `DeliveryResult` is the provider's recorded outcome.
    """

    async def get_email_delivery(self, idempotency_key: str) -> DeliveryResult | None: ...

    async def get_sms_delivery(self, idempotency_key: str) -> DeliveryResult | None: ...


def _map_delivery(
    channel: str, idempotency_key: str, payload: Mapping[str, Any]
) -> DeliveryResult:
    state = payload.get("state", "sent")
    reference = payload.get("provider_reference")
    if not isinstance(state, str) or not state:
        raise GatewayResponseError(
            "notification provider returned an unexpected delivery result"
        )
    if reference is not None and not isinstance(reference, str):
        raise GatewayResponseError(
            "notification provider returned an unexpected delivery result"
        )
    return DeliveryResult(
        channel=channel,
        idempotency_key=idempotency_key,
        state=state,
        provider_reference=reference,
    )


class NotificationAdapter:
    """Maps `NotificationGateway` sends through injected email/SMS transports."""

    def __init__(
        self,
        email_api_key: str,
        sms_api_key: str,
        *,
        email_transport: EmailTransport | None = None,
        sms_transport: SmsTransport | None = None,
    ) -> None:
        if not email_api_key or not sms_api_key:
            raise NotificationConfigurationError(
                "notification delivery is not configured"
            )
        self._email_api_key = email_api_key
        self._sms_api_key = sms_api_key
        self._email_transport = email_transport
        self._sms_transport = sms_transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        email_transport: EmailTransport | None = None,
        sms_transport: SmsTransport | None = None,
    ) -> "NotificationAdapter":
        email_key = settings.email_api_key
        sms_key = settings.sms_api_key
        if email_key is None or sms_key is None:
            raise NotificationConfigurationError(
                "notification delivery is not configured"
            )
        return cls(
            email_key.get_secret_value(),
            sms_key.get_secret_value(),
            email_transport=email_transport,
            sms_transport=sms_transport,
        )

    async def send_email(
        self, message: EmailMessage, idempotency_key: str
    ) -> DeliveryResult:
        if self._email_transport is None:
            raise NotificationConfigurationError("email delivery is not configured")
        try:
            payload = await self._email_transport.send_email(message, idempotency_key)
        except GatewayError:
            raise
        except Exception:
            raise GatewayResponseError("email delivery failed") from None
        return _map_delivery("email", idempotency_key, payload)

    async def send_sms(self, message: SmsMessage, idempotency_key: str) -> DeliveryResult:
        if self._sms_transport is None:
            raise NotificationConfigurationError("SMS delivery is not configured")
        try:
            payload = await self._sms_transport.send_sms(message, idempotency_key)
        except GatewayError:
            raise
        except Exception:
            raise GatewayResponseError("SMS delivery failed") from None
        return _map_delivery("sms", idempotency_key, payload)
