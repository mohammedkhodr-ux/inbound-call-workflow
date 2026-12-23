"""Tests for the external gateway protocols and their configurable mocks.

Every test runs with real network access blocked at the socket layer, so a mock that opened a
connection would fail loudly instead of reaching an external system.
"""

import socket
from collections.abc import Iterable
from typing import NoReturn

import pytest
from dda_call_center.adapters.base import (
    GatewayError,
    GatewayResponseError,
    GatewayTimeoutError,
    MistralGateway,
    NotificationGateway,
    ServiceNowGateway,
    UaePassGateway,
)
from dda_call_center.adapters.mocks import (
    MockMistralGateway,
    MockNotificationGateway,
    MockServiceNowGateway,
    MockUaePassGateway,
)
from dda_call_center.models import (
    DeliveryResult,
    EmailMessage,
    OIDCIdentityExpectation,
    OIDCTokenResult,
    SmsMessage,
    Ticket,
    TicketCreate,
    TicketUpdate,
    TranscriptTurn,
    VerifiedIdentity,
)


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block outbound connections for every test in this module."""

    def _blocked(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("real network access is forbidden in adapter tests")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket.socket, "connect", _blocked)


def _identity() -> VerifiedIdentity:
    return VerifiedIdentity(
        subject="synthetic-uaepass-subject",
        full_name="Synthetic Caller",
        email="caller@example.test",
        phone_number="+971500000000",
    )


def _ticket(ticket_id: str = "INC0000001", state: str = "open") -> Ticket:
    return Ticket(
        ticket_id=ticket_id,
        subject="Synthetic ticket subject",
        description="Synthetic ticket description",
        state=state,
    )


def test_network_guard_is_active() -> None:
    with pytest.raises(AssertionError, match="real network access"):
        socket.create_connection(("127.0.0.1", 9))


# --- UAEPASS gateway -------------------------------------------------------


def _token() -> OIDCTokenResult:
    return OIDCTokenResult(
        id_token="synthetic-id-token", access_token="synthetic-access-token"
    )


def _expectation() -> OIDCIdentityExpectation:
    return OIDCIdentityExpectation(
        issuer="https://uaepass.synthetic.invalid",
        audience="synthetic-uaepass-client-id",
        nonce="synthetic-nonce",
    )


async def test_uaepass_mock_exchange_records_code_verifier_and_redirect_uri() -> None:
    mock = MockUaePassGateway(identity=_identity(), token=_token())

    result = await mock.exchange_code(
        "synthetic-code",
        "synthetic-verifier",
        "https://dda.synthetic.invalid/auth/uaepass/callback",
    )

    assert result == _token()
    assert mock.exchange_calls == [
        (
            "synthetic-code",
            "synthetic-verifier",
            "https://dda.synthetic.invalid/auth/uaepass/callback",
        )
    ]


async def test_uaepass_mock_validate_identity_records_and_returns_configured_identity() -> (
    None
):
    mock = MockUaePassGateway(identity=_identity(), token=_token())

    result = await mock.validate_identity(_token(), _expectation())

    assert result == _identity()
    assert mock.validate_calls == [(_token(), _expectation())]


async def test_uaepass_mock_raises_injected_exchange_timeout_after_recording() -> None:
    mock = MockUaePassGateway(identity=_identity(), token=_token())
    mock.error = GatewayTimeoutError("synthetic timeout")

    with pytest.raises(GatewayTimeoutError):
        await mock.exchange_code(
            "synthetic-code", "synthetic-verifier", "https://dda.synthetic.invalid/cb"
        )

    assert mock.exchange_calls == [
        ("synthetic-code", "synthetic-verifier", "https://dda.synthetic.invalid/cb")
    ]


async def test_uaepass_mock_raises_injected_validation_failure_after_recording() -> (
    None
):
    mock = MockUaePassGateway(identity=_identity(), token=_token())
    mock.validation_error = GatewayResponseError("synthetic invalid token")

    with pytest.raises(GatewayResponseError):
        await mock.validate_identity(_token(), _expectation())

    assert mock.validate_calls == [(_token(), _expectation())]


def test_uaepass_mock_satisfies_the_protocol() -> None:
    assert isinstance(MockUaePassGateway(identity=_identity()), UaePassGateway)


# --- ServiceNow gateway ----------------------------------------------------


async def test_servicenow_list_tickets_records_subject_and_returns_synthetic_tickets() -> (
    None
):
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001"), _ticket("INC0000002")])

    result = await mock.list_tickets("synthetic-uaepass-subject")

    assert [ticket.ticket_id for ticket in result] == ["INC0000001", "INC0000002"]
    assert mock.list_calls == ["synthetic-uaepass-subject"]


async def test_servicenow_get_ticket_returns_the_matching_ticket() -> None:
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001")])

    result = await mock.get_ticket("INC0000001")

    assert result.ticket_id == "INC0000001"
    assert mock.get_calls == ["INC0000001"]


async def test_servicenow_get_ticket_with_unknown_id_raises() -> None:
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001")])

    with pytest.raises(GatewayResponseError):
        await mock.get_ticket("INC9999999")


async def test_servicenow_create_ticket_records_request_and_returns_synthetic_ticket() -> (
    None
):
    mock = MockServiceNowGateway()
    request = TicketCreate(
        caller_subject="synthetic-uaepass-subject",
        subject="New synthetic subject",
        description="New synthetic description",
    )

    created = await mock.create_ticket(request)

    assert created.ticket_id
    assert created.subject == "New synthetic subject"
    assert created.description == "New synthetic description"
    assert created.state
    assert mock.create_calls == [request]
    # The synthetic ticket is retrievable afterwards, like a real created record.
    assert (await mock.get_ticket(created.ticket_id)).ticket_id == created.ticket_id


async def test_servicenow_update_ticket_records_and_applies_changes() -> None:
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001")])
    request = TicketUpdate(subject="Updated subject", state="pending")

    updated = await mock.update_ticket("INC0000001", request)

    assert updated.subject == "Updated subject"
    assert updated.state == "pending"
    assert updated.description == "Synthetic ticket description"
    assert mock.update_calls == [("INC0000001", request)]


async def test_servicenow_update_ticket_preserves_work_notes() -> None:
    """Regression: the Task 4 reviewer found the mock silently dropped `work_notes`."""

    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001")])
    request = TicketUpdate(work_notes="Synthetic work note")

    updated = await mock.update_ticket("INC0000001", request)

    assert updated.work_notes == "Synthetic work note"
    assert (await mock.get_ticket("INC0000001")).work_notes == "Synthetic work note"
    assert mock.update_calls == [("INC0000001", request)]


async def test_servicenow_escalate_ticket_records_reason() -> None:
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001")])

    result = await mock.escalate_ticket("INC0000001", "caller asked for a human")

    assert result.ticket_id == "INC0000001"
    assert mock.escalate_calls == [("INC0000001", "caller asked for a human")]


async def test_servicenow_close_ticket_with_matching_expected_state_closes() -> None:
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001", state="open")])

    closed = await mock.close_ticket(
        "INC0000001", "caller confirmed resolution", "open"
    )

    assert closed.state == "closed"
    assert mock.close_calls == [("INC0000001", "caller confirmed resolution", "open")]


async def test_servicenow_close_ticket_with_stale_expected_state_raises_and_stays_open() -> (
    None
):
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001", state="open")])

    with pytest.raises(GatewayError):
        await mock.close_ticket("INC0000001", "caller confirmed resolution", "resolved")

    assert (await mock.get_ticket("INC0000001")).state == "open"


async def test_servicenow_injected_failure_raises_and_is_recorded() -> None:
    mock = MockServiceNowGateway(tickets=[_ticket("INC0000001")])
    mock.error = GatewayResponseError("synthetic 503")

    with pytest.raises(GatewayResponseError):
        await mock.list_tickets("synthetic-uaepass-subject")
    with pytest.raises(GatewayResponseError):
        await mock.close_ticket("INC0000001", "notes", "open")

    assert mock.list_calls == ["synthetic-uaepass-subject"]
    assert mock.close_calls == [("INC0000001", "notes", "open")]


def test_servicenow_mock_satisfies_the_protocol() -> None:
    assert isinstance(MockServiceNowGateway(), ServiceNowGateway)


# --- Notification gateway --------------------------------------------------


def _email() -> EmailMessage:
    return EmailMessage(
        to="caller@example.test",
        subject="Synthetic subject",
        body="Synthetic body",
        language="en",
    )


def _sms() -> SmsMessage:
    return SmsMessage(to="+971500000000", body="Synthetic body", language="en")


async def test_notification_mock_records_messages_and_returns_sent_results() -> None:
    mock = MockNotificationGateway()

    email_result = await mock.send_email(_email(), "email-key-1")
    sms_result = await mock.send_sms(_sms(), "sms-key-1")

    assert email_result == DeliveryResult(
        channel="email",
        idempotency_key="email-key-1",
        state="sent",
        provider_reference=email_result.provider_reference,
    )
    assert email_result.provider_reference
    assert sms_result.channel == "sms"
    assert sms_result.idempotency_key == "sms-key-1"
    assert sms_result.state == "sent"
    assert mock.email_calls == [(_email(), "email-key-1")]
    assert mock.sms_calls == [(_sms(), "sms-key-1")]


async def test_notification_mock_can_return_a_failed_delivery() -> None:
    mock = MockNotificationGateway(delivery_state="failed")

    result = await mock.send_sms(_sms(), "sms-key-2")

    assert result.state == "failed"
    assert result.idempotency_key == "sms-key-2"


async def test_notification_mock_raises_injected_error_after_recording() -> None:
    mock = MockNotificationGateway()
    mock.error = GatewayTimeoutError("synthetic timeout")

    with pytest.raises(GatewayTimeoutError):
        await mock.send_email(_email(), "email-key-3")

    assert mock.email_calls == [(_email(), "email-key-3")]


def test_notification_mock_satisfies_the_protocol() -> None:
    assert isinstance(MockNotificationGateway(), NotificationGateway)


# --- Mistral gateway -------------------------------------------------------


def _transcript() -> list[TranscriptTurn]:
    return [
        TranscriptTurn(speaker="agent", text="Synthetic greeting"),
        TranscriptTurn(speaker="caller", text="Synthetic question"),
    ]


async def test_mistral_mock_returns_configured_transcript_and_records_session() -> None:
    mock = MockMistralGateway(transcript=_transcript())

    result = await mock.get_transcript("synthetic-session-id")

    assert [turn.text for turn in result] == [
        "Synthetic greeting",
        "Synthetic question",
    ]
    assert mock.transcript_calls == ["synthetic-session-id"]


async def test_mistral_mock_raises_injected_error_after_recording() -> None:
    mock = MockMistralGateway(transcript=_transcript())
    mock.error = GatewayResponseError("synthetic 503")

    with pytest.raises(GatewayResponseError):
        await mock.get_transcript("synthetic-session-id")

    assert mock.transcript_calls == ["synthetic-session-id"]


def test_mistral_mock_satisfies_the_protocol() -> None:
    assert isinstance(MockMistralGateway(), MistralGateway)


# --- Recorded requests stay inspectable ------------------------------------


def test_recorded_requests_are_independent_of_later_calls() -> None:
    """Mutating a mock's configuration must not rewrite already-recorded history."""
    tickets: Iterable[Ticket] = [_ticket("INC0000001")]
    mock = MockServiceNowGateway(tickets=tickets)
    mock.error = GatewayTimeoutError("synthetic timeout")

    assert mock.list_calls == []
    assert mock.close_calls == []
