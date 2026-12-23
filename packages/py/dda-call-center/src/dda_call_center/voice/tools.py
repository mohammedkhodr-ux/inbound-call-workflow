"""Server-side tool declarations for the DDA voice agent (plan task 8).

Phone calls support server-side tools only: client-side tools fail on a phone surface because no
handler can register there (Mistral Voice Agents documentation, "Tools"). The agent therefore
gets exactly three server-side declarations: the DDA Call API workspace connector, whose OpenAPI
allowlist (`openapi/call-api.yaml`) exposes the spec's Call API operations, plus the built-in
phone tools `transfer_call` and `hang_up`. There is no close tool anywhere: ticket closure exists
only in the post-call workflow behind transcript-verified consent (spec section 4).

`CALL_API_TOOL_NAMES` is the spec section 4 voice-agent tool allowlist, derived from the Task 6
`CallAction` allowlist plus the `get_call_context` exchange so the two cannot drift apart; tests
pin it against the spec list and the Call API OpenAPI operations.
"""

from typing import Annotated, Literal

from dda_call_center.models import DTO
from dda_call_center.services.context import CallAction
from dda_call_center.voice.prompts import Language, PromptKey, render_prompt
from pydantic import ConfigDict, Field, field_validator

# The workspace connector binding the DDA Call API (openapi/call-api.yaml). Deployment binds the
# real connector under this id; building the configuration creates nothing.
CALL_API_CONNECTOR_ID = "dda-call-api"

# Spec section 4 voice-agent tool allowlist, in spec order: the context exchange plus every
# Task 6 call-session action.
CALL_API_TOOL_NAMES: tuple[str, ...] = ("get_call_context",) + tuple(
    action.value for action in CallAction
)

# The pilot transfer target is the Genesys human queue over SIP forwarding (spec section 3).
# The .invalid TLD (RFC 2606) can never resolve, so no real call can route until deployment
# replaces this placeholder with the queue's real SIP address; no real number is committed.
PILOT_TRANSFER_SIP_URI = "sip:dda-human-queue@genesys.example.invalid"


class ToolDTO(DTO):
    model_config = ConfigDict(extra="forbid")


class ConnectorTool(ToolDTO):
    """A server-side workspace connector tool (documented form: type + connector_id)."""

    type: Literal["connector"] = "connector"
    connector_id: str = Field(min_length=1)


class PhoneDestination(ToolDTO):
    """A transfer target phone number in E.164 format."""

    type: Literal["phone"] = "phone"
    number: str = Field(pattern=r"^\+[1-9]\d{6,14}$")


class SipDestination(ToolDTO):
    """A transfer target SIP URI."""

    type: Literal["sip"] = "sip"
    uri: str = Field(pattern=r"^sip:[^\s@]+@[^\s@]+\.[^\s@]+$")


DestinationAddress = Annotated[PhoneDestination | SipDestination, Field(discriminator="type")]


class TransferDestination(ToolDTO):
    """One transfer target; the model reads only `id` and `condition` (documented limits)."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    condition: str = Field(min_length=1, max_length=200)
    destination: DestinationAddress


class TransferCallTool(ToolDTO):
    """The built-in phone tool that transfers the caller to a listed destination, then leaves."""

    type: Literal["transfer_call"] = "transfer_call"
    destinations: tuple[TransferDestination, ...]

    @field_validator("destinations")
    @classmethod
    def _destinations_within_documented_limits(
        cls, value: tuple[TransferDestination, ...]
    ) -> tuple[TransferDestination, ...]:
        if not 1 <= len(value) <= 10:
            raise ValueError("transfer_call declares between 1 and 10 destinations")
        return value


class HangUpTool(ToolDTO):
    """The built-in phone tool that ends the call after the agent finishes speaking."""

    type: Literal["hang_up"] = "hang_up"


ToolDeclaration = Annotated[
    ConnectorTool | TransferCallTool | HangUpTool, Field(discriminator="type")
]


def default_transfer_destinations(language: Language) -> tuple[TransferDestination, ...]:
    """The pilot's single human-queue destination, with a localized model-facing condition."""

    return (
        TransferDestination(
            id="human-queue",
            condition=render_prompt(PromptKey.TRANSFER_CONDITION, language),
            destination=SipDestination(uri=PILOT_TRANSFER_SIP_URI),
        ),
    )


def build_tools(
    language: Language,
    transfer_destinations: tuple[TransferDestination, ...] | None = None,
) -> tuple[ToolDeclaration, ...]:
    """The agent's server-side tools: the Call API connector plus transfer_call and hang_up."""

    destinations = (
        default_transfer_destinations(language)
        if transfer_destinations is None
        else transfer_destinations
    )
    return (
        ConnectorTool(connector_id=CALL_API_CONNECTOR_ID),
        TransferCallTool(destinations=destinations),
        HangUpTool(),
    )
