"""`GET /health`: the DDA app's status answer for humans and smoke checks."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: Literal["ok"]


router = APIRouter()


@router.get(
    "",
    operation_id="dda_health",
    summary="Answer 200 with the app's status",
    description=(
        "Liveness answer for humans and smoke checks. Returns 200 with {\"status\": \"ok\"}; "
        "it stores nothing, reads no credential, and reveals no caller data."
    ),
)
def health() -> HealthResponse:
    return HealthResponse(status="ok")
