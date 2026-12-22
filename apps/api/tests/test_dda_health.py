"""Task 1 baseline: the DDA app factory, its health route, and settings error hygiene."""

import traceback

import pytest
from fastapi.testclient import TestClient

from env.dda_call_center import Settings, SettingsError


def test_get_health_returns_ok() -> None:
    from api.dda import create_app

    settings = Settings.from_env()
    app = create_app(settings)
    client = TestClient(app)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    # Later tasks read the settings off the app the factory built.
    assert app.state.settings is settings


def test_settings_errors_never_include_secret_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected secret must surface as a value-free error, in the message and the traceback."""
    sentinel = "webhook-secret-sentinel-value"  # too short for the signing-secret floor
    monkeypatch.setenv("MISTRAL_WEBHOOK_SECRET", sentinel)

    with pytest.raises(SettingsError) as excinfo:
        Settings.from_env()

    assert sentinel not in str(excinfo.value)
    assert sentinel not in "".join(traceback.format_exception(excinfo.value))
