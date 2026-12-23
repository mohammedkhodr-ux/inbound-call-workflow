"""Route tests for the operator session API (plan task 3).

Sign-in (POST /api/operator/session) requires a same-origin Origin and mints the synthetic
demo identity only when the demo is explicitly enabled; sign-out (DELETE) requires the session
cookie plus the CSRF header, revokes the server-side record, and clears both cookies. Only
SHA-256 hashes are persisted, and every failure answers value-free. All identities and tokens
are synthetic; the suite runs against a disposable loopback Postgres.
"""

import hashlib
from collections.abc import AsyncIterator

import pytest
from dda_call_center.db import get_session
from dda_call_center.operator.repository import OperatorRepository
from env.dda_call_center import Settings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    database_url as database_url,
)
from support.dda import (
    make_client,
    make_settings,
)
from support.dda import (
    sessions as sessions,
)

SESSION_PATH = "/api/operator/session"
SESSION_COOKIE = "dda_operator_session"
CSRF_COOKIE = "dda_operator_csrf"
CSRF_HEADER = "x-operator-csrf"
ORIGIN = "http://testserver"


def _build_app(
    settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> FastAPI:
    # Imported lazily: importing `api.main` constructs its module-level app, which tests do
    # only after conftest has disabled telemetry (see apps/api/tests/conftest.py).
    from api.dda import create_app

    app = create_app(settings)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    return app


async def _sign_in(
    client: AsyncClient, *, operator_id: str = "synthetic-operator"
) -> Response:
    return await client.post(
        SESSION_PATH,
        json={"operator_id": operator_id},
        headers={"Origin": ORIGIN},
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.mark.asyncio
async def test_sign_in_rejects_cross_origin(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_app(make_settings(operator_demo_enabled=True), sessions)
    async with make_client(app) as client:
        for origin in (
            "https://attacker.example",
            "null",
            "http://testserver.evil.example",
            "http://testserver:9999",
            "https://testserver",
        ):
            response = await client.post(
                SESSION_PATH,
                json={"operator_id": "synthetic-operator"},
                headers={"Origin": origin},
            )
            assert response.status_code == 403, origin
            assert SESSION_COOKIE not in response.headers.get("set-cookie", "")

        # A missing Origin fails closed too.
        response = await client.post(
            SESSION_PATH, json={"operator_id": "synthetic-operator"}
        )
        assert response.status_code == 403

        # The same-origin sign-in succeeds.
        response = await _sign_in(client)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_sign_in_sets_hashed_session_and_readable_csrf_cookies(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_app(make_settings(operator_demo_enabled=True), sessions)
    async with make_client(app) as client:
        response = await _sign_in(client)
        assert response.status_code == 200

        # The body carries display identity only, never a raw token.
        body = response.json()
        assert set(body) == {"operator_id", "role", "expires_at"}
        assert body["operator_id"] == "synthetic-operator"
        assert body["role"] == "operator"

        cookies = response.headers.get_list("set-cookie")
        session_cookie = next(c for c in cookies if c.startswith(f"{SESSION_COOKIE}="))
        csrf_cookie = next(c for c in cookies if c.startswith(f"{CSRF_COOKIE}="))
        assert "httponly" in session_cookie.lower()
        assert "httponly" not in csrf_cookie.lower()
        for cookie in (session_cookie, csrf_cookie):
            lowered = cookie.lower()
            assert "samesite=lax" in lowered
            assert "path=/" in lowered
            assert "max-age=3600" in lowered
            assert "secure" not in lowered  # plain HTTP in this suite

        session_token = client.cookies.get(SESSION_COOKIE)
        csrf_token = client.cookies.get(CSRF_COOKIE)
        assert session_token and csrf_token
        assert session_token != csrf_token

        # The server persists only SHA-256 hashes of the raw cookie values.
        async with sessions() as session:
            record = await OperatorRepository(session).get_session_by_token_hash(
                _digest(session_token)
            )
            assert record is not None
            assert record.session_token_hash != session_token
            assert record.csrf_secret_hash == _digest(csrf_token)
            assert record.csrf_secret_hash != csrf_token


@pytest.mark.asyncio
async def test_sign_in_refuses_disabled_demo_and_unlisted_identities(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    disabled = _build_app(make_settings(operator_demo_enabled=False), sessions)
    async with make_client(disabled) as client:
        response = await _sign_in(client)
        assert response.status_code == 403
        assert SESSION_COOKIE not in response.headers.get("set-cookie", "")

    enabled = _build_app(make_settings(operator_demo_enabled=True), sessions)
    async with make_client(enabled) as client:
        response = await _sign_in(client, operator_id="someone-else")
        assert response.status_code == 403
        assert "someone-else" not in response.text
        assert SESSION_COOKIE not in response.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_mutations_require_csrf(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_app(make_settings(operator_demo_enabled=True), sessions)
    async with make_client(app) as client:
        # No session cookie at all: unauthenticated, before any CSRF consideration.
        response = await client.delete(SESSION_PATH)
        assert response.status_code == 401

        await _sign_in(client)

        # An authenticated mutation without the CSRF header is rejected.
        response = await client.delete(SESSION_PATH)
        assert response.status_code == 403

        # A wrong CSRF token is rejected.
        response = await client.delete(
            SESSION_PATH, headers={CSRF_HEADER: "wrong-token"}
        )
        assert response.status_code == 403

        # The session token is not the CSRF secret either.
        response = await client.delete(
            SESSION_PATH,
            headers={CSRF_HEADER: client.cookies.get(SESSION_COOKIE) or ""},
        )
        assert response.status_code == 403

        # The readable CSRF cookie value, sent back in the header, succeeds.
        csrf_token = client.cookies.get(CSRF_COOKIE) or ""
        response = await client.delete(SESSION_PATH, headers={CSRF_HEADER: csrf_token})
        assert response.status_code == 204


@pytest.mark.asyncio
async def test_sign_out_revokes_the_server_record_and_clears_cookies(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_app(make_settings(operator_demo_enabled=True), sessions)
    async with make_client(app) as client:
        await _sign_in(client)
        session_token = client.cookies.get(SESSION_COOKIE) or ""
        csrf_token = client.cookies.get(CSRF_COOKIE) or ""

        response = await client.delete(SESSION_PATH, headers={CSRF_HEADER: csrf_token})
        assert response.status_code == 204

        # Both cookies are cleared: empty value, Max-Age=0, same Path.
        cleared = response.headers.get_list("set-cookie")
        for name in (SESSION_COOKIE, CSRF_COOKIE):
            cookie = next(c for c in cleared if c.startswith(f"{name}="))
            assert cookie.split(";", 1)[0] in (f"{name}=", f'{name}=""')
            assert "max-age=0" in cookie.lower()
            assert "path=/" in cookie.lower()

        # The server record is revoked...
        async with sessions() as session:
            record = await OperatorRepository(session).get_session_by_token_hash(
                _digest(session_token)
            )
            assert record is not None
            assert record.revoked_at is not None

        # ...so the old cookie no longer authenticates even when replayed explicitly.
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as replay:
            replay.cookies.set(SESSION_COOKIE, session_token)
            response = await replay.delete(
                SESSION_PATH, headers={CSRF_HEADER: csrf_token}
            )
            assert response.status_code == 401


@pytest.mark.asyncio
async def test_session_cookies_are_secure_only_on_https(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_app(make_settings(operator_demo_enabled=True), sessions)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        response = await client.post(
            SESSION_PATH,
            json={"operator_id": "synthetic-operator"},
            headers={"Origin": "https://testserver"},
        )
        assert response.status_code == 200
        cookies = response.headers.get_list("set-cookie")
        assert any(c.startswith(f"{SESSION_COOKIE}=") for c in cookies)
        for cookie in cookies:
            assert "secure" in cookie.lower()


def test_operator_route_groups_declare_their_access_rules() -> None:
    from api.operator.dependencies import require_operator
    from api.routers.api import operator as operator_group
    from api.routers.api.operator import secured
    from fastapi import params
    from mistralai_capabilities.fastapi.routing import anonymous_paths

    # The group names its segment and declares its rule empty, explicitly: sign-in must be
    # reachable without a session, and the declaration is what keeps the subtree fail-closed.
    assert operator_group.segment == "operator"
    assert operator_group.dependencies == ()

    # The secured child hangs off the same path and cascades require_operator to every
    # route module placed beneath it.
    assert secured.segment == ""
    assert len(secured.dependencies) == 1
    assert isinstance(secured.dependencies[0], params.Depends)
    assert secured.dependencies[0].dependency is require_operator

    # The loader reads those declarations: sign-in is served with no router-level rule.
    assert SESSION_PATH in anonymous_paths("api.routers")


def test_operator_routes_carry_summary_and_description() -> None:
    from api.dda import create_app

    app = create_app(make_settings(operator_demo_enabled=True))
    operations = app.openapi()["paths"][SESSION_PATH]
    for method in ("post", "delete"):
        assert operations[method]["summary"]
        assert operations[method]["description"]
