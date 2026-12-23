"""The DDA call-center app factory (plan task 1 interface).

``create_app(settings)`` assembles the API app through the scaffold's own factory — the same
hooks, router tree and middleware ``api.main`` uses — and carries the given settings on
``app.state.settings`` for the route modules to read. Tests build the app through this factory so
the settings they inject are the ones the routes see.
"""

from fastapi import FastAPI

from env.dda_call_center import Settings


def create_app(settings: Settings) -> FastAPI:
    # Imported lazily: importing `api.main` constructs its module-level app, which tests do only
    # after they have disabled telemetry (see apps/api/tests/conftest.py).
    from api.main import create_app as scaffold_create_app

    app = scaffold_create_app(wire_operator_demo=False)
    app.state.settings = settings
    return app
