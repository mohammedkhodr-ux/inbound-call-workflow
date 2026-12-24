"""Executable runtime wiring for the explicitly enabled synthetic operator demo."""

import os

from env.dda_call_center import Settings
from fastapi import FastAPI

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off", "n", "f"})


def configure_operator_demo(app: FastAPI) -> None:
    """Install operator-only demo state without changing call-center provider state."""

    raw_enabled = os.environ.get("OPERATOR_DEMO_ENABLED", "").strip().lower()
    if raw_enabled in _FALSE_VALUES:
        return
    settings = Settings.from_env()
    if not settings.operator_demo_enabled:
        return

    from dda_call_center.operator.demo import demo_servicenow_gateway

    app.state.operator_settings = settings
    app.state.operator_servicenow_gateway = demo_servicenow_gateway()
