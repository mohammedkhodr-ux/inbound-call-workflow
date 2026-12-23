"""Public Call API inputs and minimal outputs; identity and ownership stay server-side."""

from typing import Literal, Self

from dda_call_center.models import DTO
from pydantic import ConfigDict, Field, model_validator


class Input(DTO):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ContextExchangeInput(Input):
    token: str = Field(min_length=1, repr=False)


class CreateTicketInput(Input):
    subject: str = Field(min_length=1)
    description: str


class UpdateTicketInput(Input):
    # Deliberately no `state`: update_ticket must never become a close_ticket backdoor.
    subject: str | None = Field(default=None, min_length=1)
    description: str | None = None
    work_notes: str | None = None

    @model_validator(mode="after")
    def require_a_change(self) -> Self:
        if all(
            value is None
            for value in (self.subject, self.description, self.work_notes)
        ):
            raise ValueError("at least one update field is required")
        return self


class EscalateTicketInput(Input):
    reason: str = Field(min_length=1)


class ClosureResponseInput(Input):
    question: str = Field(min_length=1)
    answer: str = Field(min_length=1)


class CallStateResponse(DTO):
    state: Literal["transferred", "ended"]


class ClosureResponseRecord(DTO):
    ticket_id: str = Field(min_length=1)
    response_recorded: Literal[True]
