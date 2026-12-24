"""Shared synthetic operator-route helpers (plan task 4).

Every identity, ticket, and credential used here is synthetic. The app uses the same disposed
Postgres session factory as the other DDA route tests and an injectable ServiceNow mock; no real
external system is contacted.
"""

from collections.abc import AsyncIterator

from dda_call_center.adapters.base import ServiceNowGateway
from dda_call_center.db import get_session
from env.dda_call_center import Settings
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.operator.dependencies import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE

OPERATOR_SESSION_PATH = "/api/operator/session"
OPERATOR_ORIGIN = "http://testserver"


def build_operator_app(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    servicenow: ServiceNowGateway,
) -> FastAPI:
    """Build the real route tree with disposable Postgres and mocked ServiceNow."""

    # Imported lazily so apps/api/tests/conftest.py disables telemetry before api.main is imported.
    from api.dda import create_app

    app = create_app(settings)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.state.servicenow_gateway = servicenow
    return app


async def sign_in_operator(client: AsyncClient) -> Response:
    """Sign in the sole allowlisted synthetic identity through the real Task 3 route."""

    response = await client.post(
        OPERATOR_SESSION_PATH,
        json={"operator_id": "synthetic-operator"},
        headers={"Origin": OPERATOR_ORIGIN},
    )
    assert response.status_code == 200, response.text
    assert client.cookies.get(SESSION_COOKIE)
    assert client.cookies.get(CSRF_COOKIE)
    return response


def operator_csrf_headers(client: AsyncClient) -> dict[str, str]:
    """Copy the readable synthetic CSRF cookie into its required header."""

    token = client.cookies.get(CSRF_COOKIE)
    assert token
    return {CSRF_HEADER: token}
