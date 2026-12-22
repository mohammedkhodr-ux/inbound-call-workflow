"""Shared fixtures for the generated API tests."""

from collections.abc import Collection

import pytest
from api.routers.api.internal.health import draining
from env.telemetry import env as telemetry_env
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mistralai_capabilities.fastapi.hooks import FastAPIHooks
from mistralai_capabilities.fastapi.routing import create_api_router

telemetry_env.telemetry_enabled = False


def build_app(
    *,
    hooks: FastAPIHooks | None = None,
    routers: str = "api.routers",
    prefix: str = "",
    serves: Collection[str] = (),
) -> FastAPI:
    """The app with ``hooks``; ``serves`` mounts only the route subtrees a test calls (see ``create_api_router``)."""
    # Importing api.main constructs its module-level app, so do it only after telemetry is disabled.
    from api.main import create_app

    app = create_app(
        hooks=hooks if hooks is not None else FastAPIHooks.empty(),
        router=create_api_router(routers, prefix=prefix, serves=serves),
    )
    app.dependency_overrides[draining] = lambda: False
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(build_app())
