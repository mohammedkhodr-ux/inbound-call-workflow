"""Operator session API schemas: the sign-in input and the display-only response.

The response carries display identity only — never a raw session or CSRF token; those reach
the browser exclusively through their cookies.
"""

from datetime import datetime

from dda_call_center.models import DTO
from pydantic import ConfigDict, Field


class OperatorSessionInput(DTO):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operator_id: str = Field(min_length=1)


class OperatorSessionResponse(DTO):
    operator_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    expires_at: datetime
