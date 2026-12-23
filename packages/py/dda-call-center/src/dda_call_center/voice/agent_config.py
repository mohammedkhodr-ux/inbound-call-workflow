"""Saved voice-agent configuration for the DDA call center (plan task 8).

`build_agent_config` returns the saved-agent configuration shape documented in the Mistral Voice
Agents documentation ("Agent configuration" and "Create and manage agents"): llm, stt, tts,
instructions, welcome_message, tools, and turn. The model and voice choices are the documented
ones:

- llm `mistral-small-latest`: the documented default answer model, bilingual in Arabic/English.
- stt `voxtral-mini-transcribe-realtime-3` with the ISO 639-1 `language` option: the
  documentation requires a Voxtral 3 realtime model for `stt.language`.
- tts `voxtral-mini-tts-3` (the documented recommended TTS model) with the documented Voxtral
  TTS 3 actor voices: Maryam `voice_479` (Arabic) and Margaret `voice_447` (English US).
- turn `allow_interruptions=True` (the documented default) plus the documented inactivity
  reminders, localized per language.

The configuration is pure data: building it performs no network calls and creates no Studio
agent; deployment binds it later. Tools are the server-side declarations from `tools.py`.
"""

from dda_call_center.models import DTO
from dda_call_center.voice.prompts import Language, PromptKey, render_prompt
from dda_call_center.voice.tools import ToolDeclaration, TransferDestination, build_tools
from pydantic import ConfigDict, Field, field_validator

LLM_MODEL = "mistral-small-latest"
STT_MODEL = "voxtral-mini-transcribe-realtime-3"
TTS_MODEL = "voxtral-mini-tts-3"

# Documented Voxtral TTS 3 actor voices (Mistral documentation, "Agent configuration"): Maryam
# is the Arabic voice; Margaret is an English (US) voice.
TTS_VOICE_IDS: dict[Language, str] = {
    Language.ARABIC: "voice_479",
    Language.ENGLISH: "voice_447",
}

_INACTIVITY_TIMEOUT_MS = 10000
_INACTIVITY_MAX_REMINDERS = 2


class ConfigDTO(DTO):
    model_config = ConfigDict(extra="forbid")


class LlmConfig(ConfigDTO):
    """The answer model (documented agent option `llm`)."""

    model: str = Field(min_length=1)


class SttConfig(ConfigDTO):
    """The speech-to-text model and its ISO 639-1 language (documented agent option `stt`)."""

    model: str = Field(min_length=1)
    language: str = Field(pattern=r"^[a-z]{2}$")


class TtsConfig(ConfigDTO):
    """The text-to-speech model and voice (documented agent option `tts`)."""

    model: str = Field(min_length=1)
    voice_id: str = Field(min_length=1)


class InactivityConfig(ConfigDTO):
    """Documented inactivity reminders: timeout 1000-300000 ms, 1-10 reminders, up to 5 messages."""

    timeout_ms: int
    max_reminders: int
    messages: tuple[str, ...]

    @field_validator("timeout_ms")
    @classmethod
    def _timeout_within_documented_range(cls, value: int) -> int:
        if not 1000 <= value <= 300000:
            raise ValueError("inactivity timeout_ms must be within 1000 and 300000")
        return value

    @field_validator("max_reminders")
    @classmethod
    def _reminders_within_documented_range(cls, value: int) -> int:
        if not 1 <= value <= 10:
            raise ValueError("inactivity max_reminders must be within 1 and 10")
        return value

    @field_validator("messages")
    @classmethod
    def _messages_within_documented_limits(
        cls, value: tuple[str, ...]
    ) -> tuple[str, ...]:
        if not 1 <= len(value) <= 5:
            raise ValueError("inactivity declares between 1 and 5 messages")
        if any(not 1 <= len(message) <= 500 for message in value):
            raise ValueError("each inactivity message must be within 1 and 500 characters")
        return value


class TurnConfig(ConfigDTO):
    """Turn-taking (documented agent option `turn`)."""

    allow_interruptions: bool = True
    inactivity: InactivityConfig | None = None


class VoiceAgentConfig(ConfigDTO):
    """The saved-agent configuration for one caller language (pure data, no side effects)."""

    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    language: Language
    llm: LlmConfig
    stt: SttConfig
    tts: TtsConfig
    instructions: str = Field(min_length=1)
    welcome_message: str = Field(min_length=1)
    tools: tuple[ToolDeclaration, ...]
    turn: TurnConfig


def build_agent_config(
    language: Language,
    *,
    transfer_destinations: tuple[TransferDestination, ...] | None = None,
) -> VoiceAgentConfig:
    """Build the saved-agent configuration for one caller language.

    Pure data: no network calls and no Studio agent is created. `transfer_destinations` defaults
    to the non-routable pilot placeholder; deployment passes the real Genesys human-queue target.
    """

    lang = Language(language)
    return VoiceAgentConfig(
        name=f"dda-call-center-{lang.value}",
        description=f"Digital Dubai Authority call-center pilot voice agent ({lang.value})",
        language=lang,
        llm=LlmConfig(model=LLM_MODEL),
        stt=SttConfig(model=STT_MODEL, language=lang.value),
        tts=TtsConfig(model=TTS_MODEL, voice_id=TTS_VOICE_IDS[lang]),
        instructions=render_prompt(PromptKey.SYSTEM, lang),
        welcome_message=render_prompt(PromptKey.WELCOME, lang),
        tools=build_tools(lang, transfer_destinations),
        turn=TurnConfig(
            allow_interruptions=True,
            inactivity=InactivityConfig(
                timeout_ms=_INACTIVITY_TIMEOUT_MS,
                max_reminders=_INACTIVITY_MAX_REMINDERS,
                messages=(render_prompt(PromptKey.INACTIVITY, lang),),
            ),
        ),
    )
