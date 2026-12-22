"""Task 5: UAEPASS authentication — the single-use SMS link and `GET /auth/uaepass/callback`.

The mocked boundary delivers the full callback context as query parameters (the authorization code
and state from the redirect, the ID-token nonce, the PKCE verifier and the redirect URI); the shared
OIDC state store validates every value against the persisted row before atomically consuming it.
Tests read the stored row to play that boundary honestly: the verifier never travels in the SMS
link, exactly like the production flow where the server assembles it from its own record.
"""

import asyncio
import hashlib
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from db.models.dda_call_center import CallIdentity
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.adapters.base import GatewayResponseError, GatewayTimeoutError
from dda_call_center.adapters.mocks import MockNotificationGateway, MockUaePassGateway
from dda_call_center.adapters.uaepass import UaePassAdapter
from dda_call_center.models import VerifiedIdentity
from env.dda_call_center import Settings, SettingsError
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    SYNTHETIC_REDIRECT_URI,
    SYNTHETIC_TOKEN_ENDPOINT,
    build_dda_app,
    database_url as database_url,
    genesys_body,
    genesys_signature,
    make_client,
    make_settings,
    session_factory_for,
    sessions as sessions,
)

GENESYS_WEBHOOK = "/webhooks/genesys"
CALLBACK = "/auth/uaepass/callback"


def _identity() -> VerifiedIdentity:
    return VerifiedIdentity(
        subject="synthetic-uaepass-subject",
        full_name="Synthetic Caller",
        email="synthetic@example.invalid",
        phone_number="+971500000000",
    )


def _link_url(notifications: MockNotificationGateway) -> str:
    message, _ = notifications.sms_calls[-1]
    match = re.search(r"https://\S+", message.body)
    assert match is not None, "the SMS must carry the absolute authentication link"
    return match.group(0)


async def _begin_flow(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    notifications: MockNotificationGateway,
) -> tuple[dict[str, str], str]:
    """Run signed intake and return (callback params, call id) for the texted link."""

    body = genesys_body()
    intake = await client.post(
        GENESYS_WEBHOOK,
        content=body,
        headers={"x-genesys-signature": genesys_signature(body)},
    )
    assert intake.status_code == 200
    call_id = intake.json()["id"]

    query = parse_qs(urlsplit(_link_url(notifications)).query)
    state = query["state"][0]
    # White-box: the stored row holds the verifier and redirect URI the boundary assembles.
    async with sessions() as session:
        row = await session.scalar(
            select(OIDCStateRow).where(
                OIDCStateRow.state_hash == hashlib.sha256(state.encode()).hexdigest()
            )
        )
    assert row is not None
    assert str(row.call_id) == call_id
    params = {
        "code": "synthetic-authorization-code",
        "state": state,
        "nonce": query["nonce"][0],
        "code_verifier": row.code_verifier,
        "redirect_uri": row.redirect_uri,
    }
    return params, call_id


@pytest.mark.asyncio
async def test_successful_callback_exchanges_the_code_and_persists_the_identity(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        params, call_id = await _begin_flow(client, sessions, notifications)
        response = await client.get(CALLBACK, params=params)

    assert response.status_code == 200
    payload = response.json()
    assert payload["subject"] == "synthetic-uaepass-subject"
    assert payload["full_name"] == "Synthetic Caller"
    assert payload["authenticated_at"] is not None

    # The exchange used the stored verifier, not anything the callback supplied.
    assert uaepass.exchange_calls == [
        ("synthetic-authorization-code", params["code_verifier"])
    ]
    async with sessions() as session:
        identity = await session.scalar(
            select(CallIdentity).where(CallIdentity.call_id == call_id)
        )
    assert identity is not None
    assert identity.subject == "synthetic-uaepass-subject"
    assert identity.authenticated_at.tzinfo is not None


@pytest.mark.asyncio
async def test_the_sms_link_is_single_use(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        params, call_id = await _begin_flow(client, sessions, notifications)
        first = await client.get(CALLBACK, params=params)
        replay = await client.get(CALLBACK, params=params)

    assert first.status_code == 200
    assert replay.status_code == 401
    assert len(uaepass.exchange_calls) == 1
    async with sessions() as session:
        identity_count = await session.scalar(
            select(func.count())
            .select_from(CallIdentity)
            .where(CallIdentity.call_id == call_id)
        )
    assert identity_count == 1


@pytest.mark.asyncio
async def test_two_independent_workers_allow_exactly_one_success_for_the_same_callback(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """Cross-instance replay: two apps on separate engines share one Postgres row."""

    notifications = MockNotificationGateway()
    first_uaepass = MockUaePassGateway(_identity())
    second_uaepass = MockUaePassGateway(_identity())
    app_a = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=first_uaepass,
        notification_gateway=notifications,
    )

    async with session_factory_for(database_url) as other_sessions:
        app_b = build_dda_app(
            make_settings(),
            other_sessions,
            uaepass_gateway=second_uaepass,
            notification_gateway=notifications,
        )
        async with make_client(app_a) as client_a, make_client(app_b) as client_b:
            # Cross-instance replay: worker A consumes, worker B's replay of the same callback fails.
            params, call_id = await _begin_flow(client_a, sessions, notifications)
            consumed = await client_a.get(CALLBACK, params=params)
            assert consumed.status_code == 200
            replay = await client_b.get(CALLBACK, params=params)
            assert replay.status_code == 401

            # Concurrent callbacks against two independent workers allow exactly one success.
            params2, _ = await _begin_flow(client_a, sessions, notifications)
            first, second = await asyncio.gather(
                client_a.get(CALLBACK, params=params2),
                client_b.get(CALLBACK, params=params2),
            )

    assert sorted([first.status_code, second.status_code]) == [200, 401]
    exchanges = first_uaepass.exchange_calls + second_uaepass.exchange_calls
    assert len(exchanges) == 2  # one per flow; the replays never reached the exchange
    async with sessions() as session:
        identity_count = await session.scalar(
            select(func.count())
            .select_from(CallIdentity)
            .where(CallIdentity.call_id == call_id)
        )
    assert identity_count == 1


@pytest.mark.asyncio
async def test_redirect_uri_mismatch_is_rejected_without_consuming_the_state(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        params, _ = await _begin_flow(client, sessions, notifications)
        attacked = await client.get(
            CALLBACK,
            params={**params, "redirect_uri": "https://attacker.invalid/callback"},
        )
        relative = await client.get(
            CALLBACK, params={**params, "redirect_uri": "/auth/uaepass/callback"}
        )
        # The invalid attempts must not have consumed the row: the valid callback still works.
        valid = await client.get(CALLBACK, params=params)

    assert attacked.status_code == 401
    assert relative.status_code == 401
    assert valid.status_code == 200
    assert len(uaepass.exchange_calls) == 1


@pytest.mark.asyncio
async def test_nonce_and_pkce_mismatches_are_rejected_without_consuming_the_state(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        params, _ = await _begin_flow(client, sessions, notifications)
        wrong_nonce = await client.get(
            CALLBACK, params={**params, "nonce": "synthetic-wrong-nonce"}
        )
        wrong_verifier = await client.get(
            CALLBACK, params={**params, "code_verifier": "x" * 43}
        )
        valid = await client.get(CALLBACK, params=params)

    assert wrong_nonce.status_code == 401
    assert wrong_verifier.status_code == 401
    assert valid.status_code == 200
    assert len(uaepass.exchange_calls) == 1


@pytest.mark.asyncio
async def test_a_provider_failure_completes_no_authentication(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(
        _identity(), error=GatewayTimeoutError("synthetic timeout")
    )
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        params, call_id = await _begin_flow(client, sessions, notifications)
        response = await client.get(CALLBACK, params=params)

    assert response.status_code == 502
    async with sessions() as session:
        identity_count = await session.scalar(
            select(func.count())
            .select_from(CallIdentity)
            .where(CallIdentity.call_id == call_id)
        )
    assert identity_count == 0


def test_a_relative_redirect_uri_setting_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OIDC_REDIRECT_URI", "/auth/uaepass/callback")

    with pytest.raises(SettingsError) as excinfo:
        Settings.from_env()

    assert "oidc_redirect_uri" in str(excinfo.value)
    assert "/auth/uaepass/callback" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_an_unconfigured_redirect_uri_blocks_the_flow(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(oidc_redirect_uri=None),
        sessions,
        uaepass_gateway=MockUaePassGateway(_identity()),
        notification_gateway=notifications,
    )
    body = genesys_body()

    async with make_client(app) as client:
        response = await client.post(
            GENESYS_WEBHOOK,
            content=body,
            headers={"x-genesys-signature": genesys_signature(body)},
        )

    assert response.status_code == 503
    assert notifications.sms_calls == []


class _FakeTransport:
    """Records the token request and answers a synthetic payload; performs no network I/O."""

    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def post_form(self, url: str, form: dict[str, str]) -> dict[str, object]:
        self.calls.append((url, dict(form)))
        return self._payload


@pytest.mark.asyncio
async def test_the_uaepass_adapter_exchanges_through_its_injected_transport() -> None:
    transport = _FakeTransport(
        {
            "sub": "synthetic-subject",
            "name": "Synthetic Caller",
            "email": "synthetic@example.invalid",
            "phone_number": "+971500000000",
        }
    )
    adapter = UaePassAdapter.from_settings(make_settings(), transport=transport)

    identity = await adapter.exchange_code(
        "synthetic-code", "synthetic-verifier".ljust(43, "x")
    )

    assert identity.subject == "synthetic-subject"
    assert identity.full_name == "Synthetic Caller"
    assert identity.email == "synthetic@example.invalid"
    assert identity.phone_number == "+971500000000"
    assert len(transport.calls) == 1
    url, form = transport.calls[0]
    assert url == SYNTHETIC_TOKEN_ENDPOINT
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "synthetic-code"
    assert form["code_verifier"] == "synthetic-verifier".ljust(43, "x")
    assert form["redirect_uri"] == SYNTHETIC_REDIRECT_URI
    assert form["client_id"] == "synthetic-uaepass-client-id"
    assert form["client_secret"] == "synthetic-uaepass-client-secret-0123456789"


@pytest.mark.asyncio
async def test_the_uaepass_adapter_rejects_a_payload_without_a_subject() -> None:
    transport = _FakeTransport({"name": "No Subject"})
    adapter = UaePassAdapter.from_settings(make_settings(), transport=transport)

    with pytest.raises(GatewayResponseError):
        await adapter.exchange_code(
            "synthetic-code", "synthetic-verifier".ljust(43, "x")
        )
