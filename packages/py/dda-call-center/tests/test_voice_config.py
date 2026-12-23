"""Task 8: the saved voice-agent configuration and its server-side tool allowlist.

Every test builds the real configuration with synthetic data and mocks only — no network, and no
Studio agent is created or deployed. The tests pin: CALL_API_TOOL_NAMES exactly matching the spec
allowlist and the Task 6 Call API, server-side tool types only, transfer_call and hang_up present,
no close tool anywhere, the documented Mistral STT/LLM/TTS models and voices per language,
localized instructions and turn settings, and configuration-shape validation.
"""

import json
import re
import socket
from pathlib import Path
from typing import NoReturn

import pytest
from dda_call_center.services.context import CallAction
from dda_call_center.voice.agent_config import (
    LLM_MODEL,
    STT_MODEL,
    TTS_MODEL,
    TTS_VOICE_IDS,
    VoiceAgentConfig,
    build_agent_config,
)
from dda_call_center.voice.prompts import Language, PromptKey, render_prompt
from dda_call_center.voice.tools import (
    CALL_API_CONNECTOR_ID,
    CALL_API_TOOL_NAMES,
    ConnectorTool,
    HangUpTool,
    PhoneDestination,
    SipDestination,
    TransferCallTool,
    TransferDestination,
    build_tools,
)
from pydantic import ValidationError

ARABIC_CHARS = re.compile(r"[\u0600-\u06ff]")

# Spec section 4 voice-agent tool allowlist, in spec order.
SPEC_ALLOWLIST = (
    "get_call_context",
    "list_caller_tickets",
    "get_ticket_details",
    "create_ticket",
    "update_ticket",
    "escalate_ticket",
    "record_closure_response",
    "transfer_call",
    "hang_up",
)

SERVER_SIDE_TOOL_TYPES = {"connector", "transfer_call", "hang_up"}


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block outbound connections for every test in this module."""

    def _blocked(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("real network access is forbidden in voice config tests")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket.socket, "connect", _blocked)


def _transfer(config: VoiceAgentConfig) -> TransferCallTool:
    return next(tool for tool in config.tools if isinstance(tool, TransferCallTool))


def _destination(destination_id: str = "human-queue") -> TransferDestination:
    return TransferDestination(
        id=destination_id,
        condition="The caller asks for a person.",
        destination=PhoneDestination(number="+971500000000"),
    )


def test_call_api_tool_names_match_the_spec_allowlist_exactly() -> None:
    assert CALL_API_TOOL_NAMES == SPEC_ALLOWLIST
    assert "close_ticket" not in CALL_API_TOOL_NAMES


def test_call_api_tool_names_match_the_task6_call_api() -> None:
    assert set(CALL_API_TOOL_NAMES) == {action.value for action in CallAction} | {
        "get_call_context"
    }


def test_call_api_tool_names_match_the_call_api_openapi_operations() -> None:
    openapi_path = Path(__file__).resolve().parents[4] / "openapi" / "call-api.yaml"
    operation_ids = set(re.findall(r"operationId: (\w+)", openapi_path.read_text(encoding="utf-8")))
    assert operation_ids == set(CALL_API_TOOL_NAMES)


def test_build_agent_config_english() -> None:
    config = build_agent_config(Language.ENGLISH)
    assert isinstance(config, VoiceAgentConfig)
    assert config.language is Language.ENGLISH
    assert config.llm.model == LLM_MODEL == "mistral-small-latest"
    assert config.stt.model == STT_MODEL == "voxtral-mini-transcribe-realtime-3"
    assert config.stt.language == "en"
    assert config.tts.model == TTS_MODEL == "voxtral-mini-tts-3"
    assert config.tts.voice_id == TTS_VOICE_IDS[Language.ENGLISH] == "voice_447"
    assert config.instructions == render_prompt(PromptKey.SYSTEM, Language.ENGLISH)
    assert config.welcome_message == render_prompt(PromptKey.WELCOME, Language.ENGLISH)
    assert not ARABIC_CHARS.search(config.instructions)
    assert not ARABIC_CHARS.search(config.welcome_message)


def test_build_agent_config_arabic() -> None:
    config = build_agent_config(Language.ARABIC)
    assert config.language is Language.ARABIC
    assert config.stt.language == "ar"
    assert config.tts.voice_id == TTS_VOICE_IDS[Language.ARABIC] == "voice_479"
    assert config.instructions == render_prompt(PromptKey.SYSTEM, Language.ARABIC)
    assert config.welcome_message == render_prompt(PromptKey.WELCOME, Language.ARABIC)
    assert ARABIC_CHARS.search(config.instructions)
    assert ARABIC_CHARS.search(config.welcome_message)
    assert config.name != build_agent_config(Language.ENGLISH).name


def test_tools_are_server_side_only() -> None:
    for language in Language:
        config = build_agent_config(language)
        assert {tool.type for tool in config.tools} == SERVER_SIDE_TOOL_TYPES
        connector = next(tool for tool in config.tools if isinstance(tool, ConnectorTool))
        assert connector.connector_id == CALL_API_CONNECTOR_ID
        # No client-side function tools: no function type and no handler anywhere.
        serialized = json.dumps(config.model_dump(mode="json"))
        assert '"function"' not in serialized
        assert "handler" not in serialized


def test_transfer_call_and_hang_up_are_present() -> None:
    for language in Language:
        config = build_agent_config(language)
        transfer = _transfer(config)
        hang_up = next(tool for tool in config.tools if isinstance(tool, HangUpTool))
        assert 1 <= len(transfer.destinations) <= 10
        assert hang_up.type == "hang_up"
        condition = transfer.destinations[0].condition
        if language is Language.ARABIC:
            assert ARABIC_CHARS.search(condition)
        else:
            assert not ARABIC_CHARS.search(condition)


def test_default_transfer_destination_is_a_non_routable_placeholder() -> None:
    config = build_agent_config(Language.ENGLISH)
    destination = _transfer(config).destinations[0].destination
    assert isinstance(destination, SipDestination)
    assert destination.uri.endswith(".invalid")


def test_no_close_tool_anywhere() -> None:
    assert "close_ticket" not in CALL_API_TOOL_NAMES
    for language in Language:
        config = build_agent_config(language)
        assert "close_ticket" not in json.dumps(config.model_dump(mode="json"))
        for tool in config.tools:
            assert "close_ticket" not in json.dumps(tool.model_dump(mode="json"))
        for key in PromptKey:
            prompt = render_prompt(key, language, ticket_id="INC0000001")
            assert "close_ticket" not in prompt


def test_turn_taking_and_inactivity_are_configured_and_localized() -> None:
    for language in Language:
        config = build_agent_config(language)
        assert config.turn.allow_interruptions is True
        inactivity = config.turn.inactivity
        assert inactivity is not None
        assert 1000 <= inactivity.timeout_ms <= 300000
        assert 1 <= inactivity.max_reminders <= 10
        assert 1 <= len(inactivity.messages) <= 5
        for message in inactivity.messages:
            assert 1 <= len(message) <= 500
        assert inactivity.messages == (render_prompt(PromptKey.INACTIVITY, language),)


def test_documented_tool_dictionary_forms() -> None:
    dumped = [tool.model_dump(mode="json") for tool in build_tools(Language.ENGLISH)]
    assert {"type": "connector", "connector_id": CALL_API_CONNECTOR_ID} in dumped
    assert {"type": "hang_up"} in dumped
    transfer = next(item for item in dumped if item["type"] == "transfer_call")
    assert set(transfer) == {"type", "destinations"}


def test_configuration_shape_validates_with_mock_destinations() -> None:
    destinations = (
        _destination("human-queue"),
        TransferDestination(
            id="vip-support",
            condition="The caller reports an urgent issue.",
            destination=SipDestination(uri="sip:support@pbx.example.com"),
        ),
    )
    config = build_agent_config(Language.ENGLISH, transfer_destinations=destinations)
    transfer = _transfer(config)
    assert transfer.destinations == destinations
    dumped = transfer.model_dump(mode="json")
    assert dumped["type"] == "transfer_call"
    assert dumped["destinations"][0]["destination"] == {
        "type": "phone",
        "number": "+971500000000",
    }
    assert dumped["destinations"][1]["destination"] == {
        "type": "sip",
        "uri": "sip:support@pbx.example.com",
    }


def test_invalid_tool_shapes_are_rejected() -> None:
    with pytest.raises(ValidationError):
        TransferDestination(
            id="human-queue", condition="c", destination=PhoneDestination(number="123")
        )
    with pytest.raises(ValidationError):
        TransferDestination(
            id="human-queue",
            condition="c",
            destination=SipDestination(uri="https://example.com"),
        )
    with pytest.raises(ValidationError):
        TransferDestination(
            id="Bad ID", condition="c", destination=PhoneDestination(number="+971500000000")
        )
    with pytest.raises(ValidationError):
        TransferDestination(
            id="human-queue",
            condition="x" * 201,
            destination=PhoneDestination(number="+971500000000"),
        )
    with pytest.raises(ValidationError):
        build_agent_config(Language.ENGLISH, transfer_destinations=())
    with pytest.raises(ValidationError):
        build_agent_config(
            Language.ENGLISH,
            transfer_destinations=tuple(_destination(f"d{index}") for index in range(11)),
        )


def test_unsupported_language_is_rejected() -> None:
    with pytest.raises(ValueError):
        build_agent_config("fr")  # type: ignore[arg-type]
