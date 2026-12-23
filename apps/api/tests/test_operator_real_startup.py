"""Regression tests for the executable synthetic operator demo composition."""

import os
import subprocess
import sys
from textwrap import dedent

import pytest
from dda_call_center.operator.demo import demo_servicenow_gateway, seed_operator_demo
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import database_url as database_url
from support.dda import sessions as sessions


def _run_python(source: str, **overrides: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "TELEMETRY_ENABLED": "false",
            "MISTRAL_SDK_TELEMETRY": "false",
            "MISTRAL_SECRETS_ENABLED": "false",
            "TEMPORAL_PAYLOAD_ENCRYPTION": "null",
            "OPERATOR_DEMO_ENABLED": "false",
            "OPERATOR_SESSION_TTL_SECONDS": "3600",
        }
    )
    env.update(overrides)
    return subprocess.run(
        [sys.executable, "-c", dedent(source)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


@pytest.mark.asyncio
async def test_actual_executable_app_runs_synthetic_operator_demo(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    gateway = demo_servicenow_gateway()
    async with sessions() as session:
        result = await seed_operator_demo(session, gateway)
    assert result.created is True

    completed = _run_python(
        """
        import asyncio
        from httpx import ASGITransport, AsyncClient
        from api.main import app
        from dda_call_center.operator.demo import DEMO_CALL_IDS

        async def main():
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                sign_in = await client.post(
                    "/api/operator/session",
                    json={"operator_id": "synthetic-operator"},
                    headers={"Origin": "http://testserver"},
                )
                assert sign_in.status_code == 200, sign_in.text
                assert hasattr(app.state, "operator_settings")
                assert hasattr(app.state, "operator_servicenow_gateway")
                assert not hasattr(app.state, "servicenow_gateway")

                queue = await client.get("/api/operator/calls")
                assert queue.status_code == 200, queue.text
                items = queue.json()
                assert len(items) == 3
                assert all(item["ticket_count"] == 1 for item in items)

                call_id = str(DEMO_CALL_IDS[0])
                detail = await client.get(f"/api/operator/calls/{call_id}")
                assert detail.status_code == 200, detail.text
                ticket_id = detail.json()["tickets"][0]["ticket_id"]
                csrf = client.cookies.get("dda_operator_csrf")
                assert csrf
                headers = {
                    "x-operator-csrf": csrf,
                    "Idempotency-Key": "real-startup-note",
                }
                payload = {
                    "call_id": call_id,
                    "note": "Synthetic real-startup note",
                    "reason": "Synthetic real-startup reason",
                }
                path = f"/api/operator/tickets/{ticket_id}/work-notes"
                note = await client.post(path, json=payload, headers=headers)
                assert note.status_code == 200, note.text
                repeated = await client.post(path, json=payload, headers=headers)
                assert repeated.status_code == 200, repeated.text
                assert repeated.json() == note.json()
                marker = "[dda-operator:operator:work-note:real-startup-note]"
                assert note.json()["ticket"]["work_notes"].count(marker) == 1
                assert not hasattr(app.state, "servicenow_gateway")

        asyncio.run(main())
        """,
        DATABASE_URL=database_url,
        OPERATOR_DEMO_ENABLED="true",
    )
    assert completed.returncode == 0, completed.stderr[-6000:]


def test_actual_executable_app_keeps_demo_disabled_fail_closed() -> None:
    completed = _run_python(
        """
        from fastapi.testclient import TestClient
        from api.main import app

        assert not hasattr(app.state, "operator_settings")
        assert not hasattr(app.state, "operator_servicenow_gateway")
        assert not hasattr(app.state, "servicenow_gateway")
        client = TestClient(app, base_url="http://testserver")
        response = client.post(
            "/api/operator/session",
            json={"operator_id": "synthetic-operator"},
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 503, response.text
        assert response.json() == {"detail": "operator sign-in is not configured"}
        """
    )
    assert completed.returncode == 0, completed.stderr[-6000:]


def test_actual_executable_app_rejects_invalid_demo_settings_without_values() -> None:
    sentinel = "synthetic-invalid-value-that-must-not-leak"
    completed = _run_python(
        "import api.main",
        OPERATOR_DEMO_ENABLED="true",
        OPERATOR_SESSION_TTL_SECONDS=sentinel,
    )
    assert completed.returncode != 0
    assert "operator_session_ttl_seconds" in completed.stderr
    assert sentinel not in completed.stderr
    assert sentinel not in completed.stdout
