"""Shared helpers for the DDA call-center route tests (plan task 5).

The route tests run against a disposable Postgres (`DDA_TEST_DATABASE_URL`, loopback only in this
workspace) migrated to the shipped heads. The gateway protocols are replaced by the Task 4 mocks or
by the real adapters with a fake transport, and the session dependency is overridden with a
test-local factory, so no global engine state leaks between tests and no real external system is
ever reached. All credentials and keys below are synthetic.
"""

import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import db.models  # noqa: F401  (import populates SQLModel.metadata)
import env.db
import jwt
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from db import create_engine
from dda_call_center.adapters.base import NotificationGateway, UaePassGateway
from dda_call_center.db import get_session
from env.dda_call_center import Settings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

DB_PROJECT = Path(__file__).resolve().parents[4] / "packages" / "py" / "db"
TEST_DATABASE_URL = "DDA_TEST_DATABASE_URL"

SYNTHETIC_GENESYS_SECRET = "synthetic-genesys-client-secret-0123456789"
SYNTHETIC_REDIRECT_URI = "https://dda.synthetic.invalid/auth/uaepass/callback"
SYNTHETIC_AUTHORIZATION_ENDPOINT = "https://uaepass.synthetic.invalid/authorize"
SYNTHETIC_TOKEN_ENDPOINT = "https://uaepass.synthetic.invalid/token"
SYNTHETIC_ISSUER = "https://uaepass.synthetic.invalid"
SYNTHETIC_JWKS_ENDPOINT = "https://uaepass.synthetic.invalid/jwks"
SYNTHETIC_KEY_ID = "synthetic-key"


async def _admin(url: str, statement: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


@pytest.fixture
def database_url() -> Iterator[str]:
    base_url = os.environ.get(TEST_DATABASE_URL)
    if not base_url:
        pytest.skip(
            f"{TEST_DATABASE_URL} is not set; skipping live-Postgres route tests"
        )

    name = f"dda_routes_{uuid.uuid4().hex[:12]}"
    asyncio.run(_admin(base_url, f'CREATE DATABASE "{name}"'))
    url = make_url(base_url).set(database=name).render_as_string(hide_password=False)
    config = Config(str(DB_PROJECT / "alembic.ini"))
    config.set_main_option(
        "script_location", str(DB_PROJECT / "src" / "db" / "migrations")
    )
    config.set_main_option("prepend_sys_path", str(DB_PROJECT / "src"))
    previous_url = env.db.env.database_url
    env.db.env.database_url = url
    try:
        command.upgrade(config, "heads")
        yield url
    finally:
        env.db.env.database_url = previous_url
        asyncio.run(_admin(base_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@asynccontextmanager
async def session_factory_for(
    url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """An independent session factory on its own engine and connections (NullPool)."""

    engine = create_engine(url, poolclass=NullPool)
    try:
        yield async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def sessions(
    database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with session_factory_for(database_url) as factory:
        yield factory


def make_settings(**overrides: Any) -> Settings:
    """Synthetic settings: every credential is a fake value, never a real one."""

    values: dict[str, Any] = {
        "genesys_client_secret": SYNTHETIC_GENESYS_SECRET,
        "uaepass_client_secret": "synthetic-uaepass-client-secret-0123456789",
        "oidc_redirect_uri": SYNTHETIC_REDIRECT_URI,
        "uaepass_client_id": "synthetic-uaepass-client-id",
        "uaepass_authorization_endpoint": SYNTHETIC_AUTHORIZATION_ENDPOINT,
        "uaepass_token_endpoint": SYNTHETIC_TOKEN_ENDPOINT,
        "uaepass_issuer": SYNTHETIC_ISSUER,
        "uaepass_jwks_endpoint": SYNTHETIC_JWKS_ENDPOINT,
    }
    values.update(overrides)
    return Settings(**values)


def build_dda_app(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    *,
    uaepass_gateway: UaePassGateway,
    notification_gateway: NotificationGateway,
) -> FastAPI:
    # Imported lazily: importing `api.main` constructs its module-level app, which tests do only
    # after conftest has disabled telemetry.
    from api.dda import create_app

    app = create_app(settings)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    app.state.uaepass_gateway = uaepass_gateway
    app.state.notification_gateway = notification_gateway
    return app


def make_client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def genesys_signature(raw_body: bytes, secret: str = SYNTHETIC_GENESYS_SECRET) -> str:
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def genesys_body(**overrides: Any) -> bytes:
    payload: dict[str, Any] = {
        "conversation_id": f"synthetic-conversation-{uuid.uuid4().hex}",
        "ani": "+971500000000",
        "language": "en",
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


# --- Synthetic OIDC key material and transport -------------------------------
#
# One RSA key pair per test process, generated locally: the private key signs synthetic ID tokens
# and only the public half is served through the fake JWKS endpoint. No real provider is contacted.

_SYNTHETIC_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def synthetic_jwks() -> dict[str, Any]:
    jwk = json.loads(RSAAlgorithm.to_jwk(_SYNTHETIC_PRIVATE_KEY.public_key()))
    jwk.update(kid=SYNTHETIC_KEY_ID, alg="RS256", use="sig")
    return {"keys": [jwk]}


def sign_id_token(
    *,
    nonce: str,
    issuer: str = SYNTHETIC_ISSUER,
    audience: str = "synthetic-uaepass-client-id",
    subject: str = "synthetic-uaepass-subject",
    expires_in: int = 300,
    key: Any = None,
    key_id: str = SYNTHETIC_KEY_ID,
    extra_claims: Mapping[str, Any] | None = None,
) -> str:
    """Sign a synthetic ID token with the local test key (or another key, for forgery tests)."""

    now = int(time.time())
    payload: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "sub": subject,
        "nonce": nonce,
        "iat": now,
        "exp": now + expires_in,
        "name": "Synthetic Caller",
        "email": "synthetic@example.invalid",
        "phone_number": "+971500000000",
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(
        payload,
        key if key is not None else _SYNTHETIC_PRIVATE_KEY,
        algorithm="RS256",
        headers={"kid": key_id},
    )


class FakeOIDCTransport:
    """Injectable transport serving synthetic token and JWKS payloads; performs no network I/O."""

    def __init__(
        self,
        token_payload: Mapping[str, Any] | Exception,
        jwks: Mapping[str, Any] | None = None,
    ) -> None:
        self.token_payload = token_payload
        self.jwks = dict(jwks) if jwks is not None else synthetic_jwks()
        self.post_calls: list[tuple[str, dict[str, str]]] = []
        self.get_calls: list[str] = []

    async def post_form(self, url: str, form: dict[str, str]) -> Mapping[str, Any]:
        self.post_calls.append((url, dict(form)))
        if isinstance(self.token_payload, Exception):
            raise self.token_payload
        return self.token_payload

    async def get_json(self, url: str) -> Mapping[str, Any]:
        self.get_calls.append(url)
        return self.jwks
