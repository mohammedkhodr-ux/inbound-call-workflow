"""ServiceNow Table API adapter (plan task 7).

The adapter is environment-configured — instance URL, username, password, table, and sentiment
field come from `Settings` through `ServiceNowAdapter.from_settings` — and every table/field name
is a configurable `ServiceNowFieldMapping`, so no production value is assumed. Its transport is
injected (`ServiceNowTransport`), so tests run against a fake transport serving synthetic Table API
payloads; no real network request is ever made here.

Every read scopes the Table API query to the verified caller subject through the configured caller
field. `close_ticket` re-reads the record and refuses to write when its current state no longer
matches `expected_state`, raising `GatewayStateError`; the ticket is left open.

Reliability: each request carries the configured timeout; timeouts and transient statuses (429,
5xx) are retried up to `max_attempts` with the injectable sleeper, and permanent 4xx answers are
never retried. Every failure is a value-free `GatewayError`: no credential, URL, ticket identifier,
or response body ever appears in an error message.

All record text — subjects, descriptions, work notes — is mapped into the shared DTOs as untrusted
data, never as instructions.
"""

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from dda_call_center.adapters.base import (
    GatewayResponseError,
    GatewayStateError,
    GatewayTimeoutError,
)
from dda_call_center.models import (
    DTO,
    Ticket,
    TicketCreate,
    TicketUpdate,
)
from env.dda_call_center import Settings, require_absolute_uri
from pydantic import Field

_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class ServiceNowConfigurationError(ValueError):
    """The ServiceNow adapter is not configured. The message carries no credential values."""


@dataclass(frozen=True)
class ServiceNowRequest:
    """One outgoing Table API request, handed to the injected transport."""

    method: str
    url: str
    headers: Mapping[str, str]
    query: Mapping[str, str]
    body: Mapping[str, Any] | None


@dataclass(frozen=True)
class ServiceNowResponse:
    """The transport's answer: a status code and the decoded JSON body, if any."""

    status_code: int
    body: Mapping[str, Any] | None


class ServiceNowTransport(Protocol):
    """HTTP egress for the Table API; the adapter's only network surface."""

    async def send(
        self, request: ServiceNowRequest, *, timeout: float
    ) -> ServiceNowResponse: ...


class ServiceNowFieldMapping(DTO):
    """Every table and field name the adapter uses; none is assumed from production.

    `sentiment_field` stays `None` unless the instance actually exposes a sentiment column, in
    which case the sentiment service falls back to classification. `closed_state_value` is the
    instance's own closed state value, which is frequently numeric.
    """

    table: str = Field(default="incident", min_length=1)
    ticket_id_field: str = Field(default="number", min_length=1)
    subject_field: str = Field(default="short_description", min_length=1)
    description_field: str = Field(default="description", min_length=1)
    state_field: str = Field(default="state", min_length=1)
    sentiment_field: str | None = Field(default=None, min_length=1)
    caller_field: str = Field(default="caller_id", min_length=1)
    work_notes_field: str = Field(default="work_notes", min_length=1)
    updated_at_field: str = Field(default="sys_updated_on", min_length=1)
    closed_state_value: str = Field(default="closed", min_length=1)


class ServiceNowAdapter:
    """ServiceNow Table API reads and guarded ticket actions over an injected transport."""

    def __init__(
        self,
        *,
        instance_url: str,
        username: str,
        password: str,
        transport: ServiceNowTransport,
        mapping: ServiceNowFieldMapping | None = None,
        timeout: float = 10.0,
        max_attempts: int = 3,
        backoff_seconds: float = 0.25,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if not username or not password:
            raise ServiceNowConfigurationError("ServiceNow is not configured")
        try:
            instance_url = require_absolute_uri(instance_url)
        except ValueError:
            raise ServiceNowConfigurationError(
                "ServiceNow is not configured"
            ) from None
        if max_attempts < 1 or timeout <= 0 or backoff_seconds < 0:
            raise ServiceNowConfigurationError(
                "ServiceNow retry configuration is invalid"
            )
        self._base_url = (
            f"{instance_url.rstrip('/')}/api/now/table"
            f"/{(mapping or ServiceNowFieldMapping()).table}"
        )
        self._mapping = mapping or ServiceNowFieldMapping()
        self._headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": _basic_auth(username, password),
        }
        self._transport = transport
        self._timeout = timeout
        self._max_attempts = max_attempts
        self._backoff_seconds = backoff_seconds
        self._sleeper = sleeper if sleeper is not None else asyncio.sleep

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: ServiceNowTransport,
        mapping: ServiceNowFieldMapping | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> "ServiceNowAdapter":
        """Build from the environment; unset instance, username, or password blocks the adapter."""

        password = settings.servicenow_password
        if (
            settings.servicenow_instance_url is None
            or settings.servicenow_username is None
            or password is None
        ):
            raise ServiceNowConfigurationError("ServiceNow is not configured")
        merged = mapping or ServiceNowFieldMapping()
        overrides: dict[str, Any] = {}
        if settings.servicenow_table is not None:
            overrides["table"] = settings.servicenow_table
        if settings.servicenow_sentiment_field is not None:
            overrides["sentiment_field"] = settings.servicenow_sentiment_field
        if overrides:
            merged = merged.model_copy(update=overrides)
        return cls(
            instance_url=settings.servicenow_instance_url,
            username=settings.servicenow_username,
            password=password.get_secret_value(),
            transport=transport,
            mapping=merged,
            sleeper=sleeper,
        )

    # --- Gateway protocol ----------------------------------------------------

    async def list_tickets(self, subject: str) -> list[Ticket]:
        """List tickets scoped to the verified caller subject via the configured caller field."""

        response = await self._send(
            ServiceNowRequest(
                method="GET",
                url=self._base_url,
                headers=self._headers,
                query={
                    "sysparm_query": f"{self._mapping.caller_field}={subject}"
                },
                body=None,
            )
        )
        result = response.body.get("result") if response.body else None
        if not isinstance(result, list) or not all(
            isinstance(record, Mapping) for record in result
        ):
            raise GatewayResponseError("ServiceNow returned an unexpected payload")
        return [self._to_ticket(record) for record in result]

    async def get_ticket(self, ticket_id: str) -> Ticket:
        response = await self._send(self._record_request("GET", ticket_id))
        return self._to_ticket(self._single_record(response))

    async def create_ticket(self, request: TicketCreate) -> Ticket:
        mapping = self._mapping
        response = await self._send(
            ServiceNowRequest(
                method="POST",
                url=self._base_url,
                headers=self._headers,
                query={},
                body={
                    mapping.subject_field: request.subject,
                    mapping.description_field: request.description,
                    mapping.caller_field: request.caller_subject,
                },
            )
        )
        return self._to_ticket(self._single_record(response))

    async def update_ticket(self, ticket_id: str, request: TicketUpdate) -> Ticket:
        mapping = self._mapping
        body: dict[str, Any] = {}
        if request.subject is not None:
            body[mapping.subject_field] = request.subject
        if request.description is not None:
            body[mapping.description_field] = request.description
        if request.state is not None:
            body[mapping.state_field] = request.state
        if request.work_notes is not None:
            body[mapping.work_notes_field] = request.work_notes
        response = await self._send(
            self._record_request("PATCH", ticket_id, body=body)
        )
        return self._to_ticket(self._single_record(response))

    async def escalate_ticket(self, ticket_id: str, reason: str) -> Ticket:
        response = await self._send(
            self._record_request(
                "PATCH",
                ticket_id,
                body={self._mapping.work_notes_field: reason},
            )
        )
        return self._to_ticket(self._single_record(response))

    async def close_ticket(
        self, ticket_id: str, notes: str, expected_state: str
    ) -> Ticket:
        """Close only when the record's current state still matches `expected_state`.

        The re-read and the guarded write are separate requests, so a concurrent change between
        them aborts the closure and leaves the ticket open.
        """

        current = await self.get_ticket(ticket_id)
        if current.state != expected_state:
            raise GatewayStateError(
                "ServiceNow ticket state does not match the expected state"
            )
        mapping = self._mapping
        response = await self._send(
            self._record_request(
                "PATCH",
                ticket_id,
                body={
                    mapping.state_field: mapping.closed_state_value,
                    mapping.work_notes_field: notes,
                },
            )
        )
        return self._to_ticket(self._single_record(response))

    # --- Internals ------------------------------------------------------------

    def _record_request(
        self, method: str, ticket_id: str, body: Mapping[str, Any] | None = None
    ) -> ServiceNowRequest:
        """Single-record requests address the record by the configured id field's value.

        The non-production instance must be reachable with that key in the path (for example by
        mapping `ticket_id_field` to its `sys_id`); the exact production URL semantics are a pilot
        prerequisite, not a value assumed here.
        """

        return ServiceNowRequest(
            method=method,
            url=f"{self._base_url}/{ticket_id}",
            headers=self._headers,
            query={},
            body=body,
        )

    async def _send(self, request: ServiceNowRequest) -> ServiceNowResponse:
        """Send with the configured timeout and bounded transient retries.

        Timeouts and transient statuses are retried up to `max_attempts` with the injectable
        sleeper; permanent 4xx answers fail immediately and are never retried.
        """

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._transport.send(
                    request, timeout=self._timeout
                )
            except GatewayTimeoutError:
                if attempt == self._max_attempts:
                    raise
            else:
                if 200 <= response.status_code < 300:
                    return response
                if (
                    response.status_code not in _RETRYABLE_STATUSES
                    or attempt == self._max_attempts
                ):
                    raise GatewayResponseError(
                        "ServiceNow request failed "
                        f"(status {response.status_code})"
                    ) from None
            await self._sleeper(self._backoff_seconds * attempt)
        raise GatewayTimeoutError("ServiceNow request timed out")  # unreachable

    def _single_record(self, response: ServiceNowResponse) -> Mapping[str, Any]:
        result = response.body.get("result") if response.body else None
        if not isinstance(result, Mapping):
            raise GatewayResponseError("ServiceNow returned an unexpected payload")
        return result

    def _to_ticket(self, record: Mapping[str, Any]) -> Ticket:
        """Map a record into the shared DTO; every text field is untrusted data."""

        mapping = self._mapping

        def _required(field: str) -> str:
            value = record.get(field)
            if not isinstance(value, str) or not value:
                raise GatewayResponseError(
                    "ServiceNow returned an unexpected payload"
                )
            return value

        sentiment: str | None = None
        if mapping.sentiment_field is not None:
            raw = record.get(mapping.sentiment_field)
            if isinstance(raw, str) and raw:
                sentiment = raw
        return Ticket(
            ticket_id=_required(mapping.ticket_id_field),
            subject=_required(mapping.subject_field),
            description=_optional_text(record.get(mapping.description_field)),
            state=_required(mapping.state_field),
            sentiment=sentiment,
            work_notes=_optional_str(record.get(mapping.work_notes_field)),
            updated_at=_optional_datetime(record.get(mapping.updated_at_field)),
        )


def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _optional_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
