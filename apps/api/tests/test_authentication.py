"""Task 5 (hardened): UAEPASS authentication — standard server-side OIDC with retryable claims.

The browser callback carries only `code` and `state`; the PKCE verifier, nonce, and registered
redirect URI stay server-side. ID tokens are validated with PyJWT against a synthetic JWKS served
through a fake transport (local RSA key, no network). Provider or validation failure releases the
atomic claim so the same callback can be retried; concurrent callbacks allow exactly one winner;
a verified identity can never be replaced.
"""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from db.models.dda_call_center import CallIdentity
from db.models.dda_call_center import OIDCState as OIDCStateRow
from dda_call_center.adapters.base import GatewayResponseError, GatewayTimeoutError
from dda_call_center.adapters.mocks import MockNotificationGateway, MockUaePassGateway
from dda_call_center.adapters.uaepass import UaePassAdapter
from dda_call_center.models import (
    OIDCIdentityExpectation,
    OIDCStateRecord,
    OIDCTokenResult,
    VerifiedIdentity,
)
from dda_call_center.services.authentication import (
    AuthenticationService,
    IdentityAlreadyVerifiedError,
)
from dda_call_center.services.oidc_state_store import (
    OIDCStateExistsError,
    OIDCStateStore,
    digest_state,
)
from env.dda_call_center import Settings, SettingsError
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support.dda import (
    SYNTHETIC_REDIRECT_URI,
    SYNTHETIC_TOKEN_ENDPOINT,
    FakeOIDCTransport,
    build_dda_app,
    database_url as database_url,
    genesys_body,
    genesys_signature,
    make_client,
    make_settings,
    session_factory_for,
    sessions as sessions,
    sign_id_token,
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


def _link_query(notifications: MockNotificationGateway) -> dict[str, list[str]]:
    message, _ = notifications.sms_calls[-1]
    match = re.search(r"https://\S+", message.body)
    assert match is not None, "the SMS must carry the absolute authentication link"
    return parse_qs(urlsplit(match.group(0)).query)


async def _begin_flow(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    notifications: MockNotificationGateway,
) -> tuple[str, str, str]:
    """Run signed intake; return (state, nonce, call_id) for the texted single-use link."""

    body = genesys_body()
    intake = await client.post(
        GENESYS_WEBHOOK,
        content=body,
        headers={"x-genesys-signature": genesys_signature(body)},
    )
    assert intake.status_code == 200
    query = _link_query(notifications)
    return query["state"][0], query["nonce"][0], intake.json()["id"]


async def _state_row(session: AsyncSession, state: str) -> OIDCStateRow | None:
    return await session.scalar(
        select(OIDCStateRow).where(OIDCStateRow.state_hash == digest_state(state))
    )


async def _identity_count(
    sessions: async_sessionmaker[AsyncSession], call_id: str
) -> int:
    async with sessions() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(CallIdentity)
            .where(CallIdentity.call_id == call_id)
        )
    return int(count or 0)


def _real_adapter_app(
    sessions: async_sessionmaker[AsyncSession],
    transport: FakeOIDCTransport,
    notifications: MockNotificationGateway,
    **settings_overrides: object,
):
    settings = make_settings(**settings_overrides)
    adapter = UaePassAdapter.from_settings(settings, transport=transport)
    return build_dda_app(
        settings, sessions, uaepass_gateway=adapter, notification_gateway=notifications
    )


# --- Blocker 1: the callback accepts only code and state ----------------------


@pytest.mark.asyncio
async def test_callback_rejects_browser_supplied_verifier_nonce_and_redirect_uri(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    transport = FakeOIDCTransport(token_payload={"id_token": "unused"})
    notifications = MockNotificationGateway()
    app = _real_adapter_app(sessions, transport, notifications)

    async with make_client(app) as client:
        state, nonce, call_id = await _begin_flow(client, sessions, notifications)
        base = {"code": "synthetic-code", "state": state}
        rejected = [
            await client.get(CALLBACK, params={**base, "code_verifier": "x" * 43}),
            await client.get(CALLBACK, params={**base, "nonce": nonce}),
            await client.get(
                CALLBACK, params={**base, "redirect_uri": "https://attacker.invalid/cb"}
            ),
            await client.get(CALLBACK, params={**base, "verifier": "x" * 43}),
        ]
        # The rejections must not have claimed or consumed the state: the clean callback works.
        transport.token_payload = {
            "id_token": sign_id_token(nonce=nonce),
            "userinfo": {"sub": "synthetic-uaepass-subject"},
        }
        accepted = await client.get(CALLBACK, params=base)

    assert [response.status_code for response in rejected] == [400, 400, 400, 400]
    assert accepted.status_code == 200
    assert await _identity_count(sessions, call_id) == 1


@pytest.mark.asyncio
async def test_successful_callback_exchanges_with_the_stored_verifier_and_registered_redirect_uri(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    transport = FakeOIDCTransport(token_payload={"id_token": "unused"})
    notifications = MockNotificationGateway()
    app = _real_adapter_app(sessions, transport, notifications)

    async with make_client(app) as client:
        state, nonce, call_id = await _begin_flow(client, sessions, notifications)
        async with sessions() as session:
            row = await _state_row(session, state)
            assert row is not None
            stored_verifier = row.code_verifier
        transport.token_payload = {
            "id_token": sign_id_token(nonce=nonce),
            "userinfo": {
                "sub": "synthetic-uaepass-subject",
                "name": "Synthetic Caller",
            },
        }
        response = await client.get(
            CALLBACK, params={"code": "synthetic-code", "state": state}
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["subject"] == "synthetic-uaepass-subject"
    assert payload["full_name"] == "Synthetic Caller"
    assert payload["authenticated_at"] is not None

    # The exchange used the stored verifier and the absolute registered redirect URI.
    assert len(transport.post_calls) == 1
    url, form = transport.post_calls[0]
    assert url == SYNTHETIC_TOKEN_ENDPOINT
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "synthetic-code"
    assert form["code_verifier"] == stored_verifier
    assert form["redirect_uri"] == SYNTHETIC_REDIRECT_URI
    assert form["client_id"] == "synthetic-uaepass-client-id"
    assert form["client_secret"] == "synthetic-uaepass-client-secret-0123456789"
    assert transport.get_calls == ["https://uaepass.synthetic.invalid/jwks"]
    assert await _identity_count(sessions, call_id) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["signature", "issuer", "audience", "expiry", "nonce", "userinfo_sub"]
)
async def test_id_token_validation_failures_never_persist_identity_and_release_the_claim(
    database_url: str,
    sessions: async_sessionmaker[AsyncSession],
    case: str,
) -> None:
    transport = FakeOIDCTransport(token_payload={"id_token": "unused"})
    notifications = MockNotificationGateway()
    app = _real_adapter_app(sessions, transport, notifications)

    async with make_client(app) as client:
        state, nonce, call_id = await _begin_flow(client, sessions, notifications)
        transport.token_payload = _bad_token_payload(case, nonce)
        failed = await client.get(
            CALLBACK, params={"code": "synthetic-code", "state": state}
        )

        assert failed.status_code == 502
        assert await _identity_count(sessions, call_id) == 0
        async with sessions() as session:
            row = await _state_row(session, state)
            assert row is not None
            assert row.consumed_at is None
            assert row.claim_token_hash is None  # the failure released the claim

        # The release makes the same callback retryable: a valid token now succeeds.
        transport.token_payload = {
            "id_token": sign_id_token(nonce=nonce),
            "userinfo": {"sub": "synthetic-uaepass-subject"},
        }
        retried = await client.get(
            CALLBACK, params={"code": "synthetic-code", "state": state}
        )

    assert retried.status_code == 200
    assert await _identity_count(sessions, call_id) == 1


def _bad_token_payload(case: str, nonce: str) -> dict[str, object]:
    if case == "signature":
        forged_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return {"id_token": sign_id_token(nonce=nonce, key=forged_key)}
    if case == "issuer":
        return {
            "id_token": sign_id_token(nonce=nonce, issuer="https://attacker.invalid")
        }
    if case == "audience":
        return {"id_token": sign_id_token(nonce=nonce, audience="another-client")}
    if case == "expiry":
        return {"id_token": sign_id_token(nonce=nonce, expires_in=-60)}
    if case == "nonce":
        return {"id_token": sign_id_token(nonce="synthetic-wrong-nonce")}
    if case == "userinfo_sub":
        return {
            "id_token": sign_id_token(nonce=nonce),
            "userinfo": {"sub": "someone-else", "name": "Mallory"},
        }
    raise AssertionError(f"unknown case {case}")


# --- Blocker 2: retryable atomic claims ----------------------------------------


@pytest.mark.asyncio
async def test_provider_failure_releases_the_claim_for_retry(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(identity=_identity())
    uaepass.error = GatewayTimeoutError("synthetic timeout")
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        state, _, call_id = await _begin_flow(client, sessions, notifications)
        params = {"code": "synthetic-code", "state": state}
        failed = await client.get(CALLBACK, params=params)
        assert failed.status_code == 502
        assert await _identity_count(sessions, call_id) == 0
        async with sessions() as session:
            row = await _state_row(session, state)
            assert row is not None
            assert row.consumed_at is None
            assert row.claim_token_hash is None

        uaepass.error = None
        retried = await client.get(CALLBACK, params=params)

    assert retried.status_code == 200
    assert await _identity_count(sessions, call_id) == 1
    assert len(uaepass.exchange_calls) == 2


@pytest.mark.asyncio
async def test_validation_failure_releases_the_claim_for_retry(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(identity=_identity())
    uaepass.validation_error = GatewayResponseError("synthetic invalid token")
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        state, _, call_id = await _begin_flow(client, sessions, notifications)
        params = {"code": "synthetic-code", "state": state}
        failed = await client.get(CALLBACK, params=params)
        assert failed.status_code == 502
        assert await _identity_count(sessions, call_id) == 0

        uaepass.validation_error = None
        retried = await client.get(CALLBACK, params=params)

    assert retried.status_code == 200
    assert await _identity_count(sessions, call_id) == 1


@pytest.mark.asyncio
async def test_concurrent_callbacks_allow_exactly_one_winner(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """Two apps on separate engines share one Postgres row: exactly one callback wins."""

    notifications = MockNotificationGateway()
    first_uaepass = MockUaePassGateway(identity=_identity())
    second_uaepass = MockUaePassGateway(identity=_identity())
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
            state, _, call_id = await _begin_flow(client_a, sessions, notifications)
            params = {"code": "synthetic-code", "state": state}
            first, second = await asyncio.gather(
                client_a.get(CALLBACK, params=params),
                client_b.get(CALLBACK, params=params),
            )

    assert sorted([first.status_code, second.status_code]) == [200, 401]
    exchanges = first_uaepass.exchange_calls + second_uaepass.exchange_calls
    assert len(exchanges) == 1  # the loser never reached the exchange
    assert await _identity_count(sessions, call_id) == 1


@pytest.mark.asyncio
async def test_cross_instance_replay_fails(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    first_uaepass = MockUaePassGateway(identity=_identity())
    second_uaepass = MockUaePassGateway(identity=_identity())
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
            state, _, call_id = await _begin_flow(client_a, sessions, notifications)
            params = {"code": "synthetic-code", "state": state}
            consumed = await client_a.get(CALLBACK, params=params)
            assert consumed.status_code == 200
            replay = await client_b.get(CALLBACK, params=params)

    assert replay.status_code == 401
    assert await _identity_count(sessions, call_id) == 1
    assert len(first_uaepass.exchange_calls) == 1
    assert second_uaepass.exchange_calls == []


@pytest.mark.asyncio
async def test_the_sms_link_is_single_use(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(identity=_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        state, _, call_id = await _begin_flow(client, sessions, notifications)
        params = {"code": "synthetic-code", "state": state}
        first = await client.get(CALLBACK, params=params)
        replay = await client.get(CALLBACK, params=params)

    assert first.status_code == 200
    assert replay.status_code == 401
    assert len(uaepass.exchange_calls) == 1
    assert await _identity_count(sessions, call_id) == 1


# --- Blocker 3: one active state per call, identity immutability ---------------


@pytest.mark.asyncio
async def test_begin_refuses_a_second_active_state_and_a_verified_identity(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    uaepass = MockUaePassGateway(identity=_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        state, _, call_id = await _begin_flow(client, sessions, notifications)

    call_uuid = UUID(call_id)
    async with sessions() as session:
        service = AuthenticationService(
            session, settings=make_settings(), uaepass=uaepass
        )
        # A second begin while the first state is still active is refused.
        with pytest.raises(OIDCStateExistsError):
            await service.begin_uaepass(call_uuid)
        # Completing the first flow persists the identity...
        params = {"code": "synthetic-code", "state": state}
        async with make_client(app) as client:
            completed = await client.get(CALLBACK, params=params)
        assert completed.status_code == 200
        # ...and a new flow can never replace the verified identity.
        with pytest.raises(IdentityAlreadyVerifiedError):
            await service.begin_uaepass(call_uuid)

    async with sessions() as session:
        rows = (
            await session.execute(
                select(OIDCStateRow).where(OIDCStateRow.call_id == call_uuid)
            )
        ).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_finalize_never_replaces_an_already_verified_identity(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """A second state created before the identity landed must not overwrite it at finalize."""

    uaepass = MockUaePassGateway(identity=_identity())
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(),
        sessions,
        uaepass_gateway=uaepass,
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        state, _, call_id = await _begin_flow(client, sessions, notifications)
        completed = await client.get(
            CALLBACK, params={"code": "synthetic-code", "state": state}
        )
        assert completed.status_code == 200

    call_uuid = UUID(call_id)
    # Simulate a second flow whose state was created before the first identity landed.
    async with sessions() as session:
        store = OIDCStateStore(session)
        second_state = "synthetic-second-state-" + call_id
        await store.create(
            OIDCStateRecord(
                call_id=call_uuid,
                state_hash=digest_state(second_state),
                nonce="synthetic-second-nonce",
                code_verifier="synthetic-second-verifier".ljust(43, "x"),
                redirect_uri=SYNTHETIC_REDIRECT_URI,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )

    async with make_client(app) as client:
        replaced = await client.get(
            CALLBACK, params={"code": "synthetic-code", "state": second_state}
        )

    assert replaced.status_code == 409
    async with sessions() as session:
        identities = (
            await session.execute(
                select(CallIdentity).where(CallIdentity.call_id == call_uuid)
            )
        ).all()
        second_row = await _state_row(session, second_state)
    assert len(identities) == 1
    assert identities[0][0].subject == "synthetic-uaepass-subject"
    assert second_row is not None and second_row.consumed_at is None


# --- Configuration and adapter units -------------------------------------------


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
        uaepass_gateway=MockUaePassGateway(identity=_identity()),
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


@pytest.mark.asyncio
async def test_an_unconfigured_issuer_blocks_the_callback_before_claiming(
    database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    notifications = MockNotificationGateway()
    app = build_dda_app(
        make_settings(uaepass_issuer=None),
        sessions,
        uaepass_gateway=MockUaePassGateway(identity=_identity()),
        notification_gateway=notifications,
    )

    async with make_client(app) as client:
        state, _, call_id = await _begin_flow(client, sessions, notifications)
        response = await client.get(
            CALLBACK, params={"code": "synthetic-code", "state": state}
        )

    assert response.status_code == 503
    assert await _identity_count(sessions, call_id) == 0
    async with sessions() as session:
        row = await _state_row(session, state)
        assert row is not None
        assert row.claim_token_hash is None  # the config check happens before any claim


@pytest.mark.asyncio
async def test_the_uaepass_adapter_exchanges_through_its_injected_transport() -> None:
    transport = FakeOIDCTransport(
        token_payload={
            "id_token": "synthetic-id-token",
            "access_token": "synthetic-access-token",
        }
    )
    adapter = UaePassAdapter.from_settings(make_settings(), transport=transport)

    result = await adapter.exchange_code(
        "synthetic-code", "synthetic-verifier".ljust(43, "x"), SYNTHETIC_REDIRECT_URI
    )

    assert isinstance(result, OIDCTokenResult)
    assert result.id_token == "synthetic-id-token"
    assert result.access_token == "synthetic-access-token"
    assert len(transport.post_calls) == 1
    url, form = transport.post_calls[0]
    assert url == SYNTHETIC_TOKEN_ENDPOINT
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "synthetic-code"
    assert form["code_verifier"] == "synthetic-verifier".ljust(43, "x")
    assert form["redirect_uri"] == SYNTHETIC_REDIRECT_URI
    assert form["client_id"] == "synthetic-uaepass-client-id"
    assert form["client_secret"] == "synthetic-uaepass-client-secret-0123456789"


@pytest.mark.asyncio
async def test_the_uaepass_adapter_rejects_a_payload_without_an_id_token() -> None:
    transport = FakeOIDCTransport(
        token_payload={"access_token": "synthetic-access-token"}
    )
    adapter = UaePassAdapter.from_settings(make_settings(), transport=transport)

    with pytest.raises(GatewayResponseError):
        await adapter.exchange_code(
            "synthetic-code",
            "synthetic-verifier".ljust(43, "x"),
            SYNTHETIC_REDIRECT_URI,
        )


@pytest.mark.asyncio
async def test_the_uaepass_adapter_validates_a_synthetic_id_token_end_to_end() -> None:
    nonce = "synthetic-nonce"
    transport = FakeOIDCTransport(
        token_payload={"id_token": sign_id_token(nonce=nonce)}
    )
    adapter = UaePassAdapter.from_settings(make_settings(), transport=transport)
    token = await adapter.exchange_code(
        "synthetic-code", "verifier", SYNTHETIC_REDIRECT_URI
    )

    identity = await adapter.validate_identity(
        token,
        OIDCIdentityExpectation(
            issuer="https://uaepass.synthetic.invalid",
            audience="synthetic-uaepass-client-id",
            nonce=nonce,
        ),
    )

    assert identity.subject == "synthetic-uaepass-subject"
    assert identity.full_name == "Synthetic Caller"
    assert identity.email == "synthetic@example.invalid"


@pytest.mark.asyncio
async def test_the_uaepass_adapter_rejects_a_wrong_nonce() -> None:
    transport = FakeOIDCTransport(
        token_payload={"id_token": sign_id_token(nonce="actual-nonce")}
    )
    adapter = UaePassAdapter.from_settings(make_settings(), transport=transport)
    token = await adapter.exchange_code(
        "synthetic-code", "verifier", SYNTHETIC_REDIRECT_URI
    )

    with pytest.raises(GatewayResponseError) as excinfo:
        await adapter.validate_identity(
            token,
            OIDCIdentityExpectation(
                issuer="https://uaepass.synthetic.invalid",
                audience="synthetic-uaepass-client-id",
                nonce="expected-nonce",
            ),
        )
    assert "actual-nonce" not in str(excinfo.value)
    assert "expected-nonce" not in str(excinfo.value)
