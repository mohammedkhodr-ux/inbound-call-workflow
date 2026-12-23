"""Workspace secrets fill the settings nothing else sets, and never override what something does.

Each test serves the three Secrets API routes the source calls from a local stub, so nothing leaves
the process. The source caches per API root and key, and every stub listens on its own port, so no
test sees another's cache.
"""

import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

import pytest
from env import BaseEnv, WorkspaceSecret, WorkspaceSecretsForbiddenError
from pydantic import AliasChoices, Field

_WORKSPACE = "ws-1"
_KEY = "test-key"


class _SecretsApi:
    """The Secrets API as an API key sees it: one workspace holding ``secrets``, of which ``unreadable`` are
    listed but have no value to read."""

    def __init__(
        self,
        secrets: dict[str, str],
        *,
        unreadable: frozenset[str] = frozenset(),
        status: int = 200,
        values_status: int = 200,
        page_size: int = 100,
    ) -> None:
        self.secrets = {name.lower(): value for name, value in secrets.items()}
        self.unreadable = {name.lower() for name in unreadable}
        self.status = status
        self.values_status = values_status
        self.page_size = page_size
        self.requests: list[str] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def values_requested(self) -> list[str]:
        return [
            name.removeprefix("secret:workspace:")
            for path in self.requests
            if path.startswith("/v1/secrets/values")
            for name in parse_qs(urlsplit(path).query)["names"][0].split(",")
        ]

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def _reply(self, status: int, body: object) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                api.requests.append(self.path)
                if self.headers.get("Authorization") != f"Bearer {_KEY}" or api.status != 200:
                    self._reply(api.status if api.status != 200 else 401, {"detail": "Unauthorized"})
                    return
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                if url.path == "/v1/users/me":
                    self._reply(200, {"workspace": {"id": _WORKSPACE, "name": "Default"}})
                elif url.path == f"/v1/secrets/workspaces/{_WORKSPACE}":
                    names = sorted(api.secrets.keys() | api.unreadable)
                    start = int(query.get("cursor", ["0"])[0])
                    end = start + api.page_size
                    next_cursor = str(end) if end < len(names) else None
                    items = [{"name": name, "version": 1, "status": "active"} for name in names[start:end]]
                    self._reply(200, {"items": items, "next_cursor": next_cursor})
                elif url.path == "/v1/secrets/values":
                    refs = [ref.lower() for ref in query["names"][0].split(",")]
                    missing = [ref for ref in refs if ref.removeprefix("secret:workspace:") not in api.secrets]
                    if api.values_status != 200:
                        self._reply(api.values_status, {"detail": "Unavailable"})
                    elif len(refs) > 100:
                        self._reply(422, {"detail": "at most 100 names"})
                    elif missing:
                        self._reply(404, {"detail": f"secrets could not be resolved: {missing}"})
                    else:
                        values = [
                            {"name": ref, "value": api.secrets[ref.removeprefix("secret:workspace:")]} for ref in refs
                        ]
                        self._reply(200, values)
                else:
                    self._reply(404, {"detail": "Not Found"})

        return Handler


Serve = Callable[..., _SecretsApi]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Iterator[Serve]:
    servers: list[_SecretsApi] = []

    def start(secrets: dict[str, str], **options: Any) -> _SecretsApi:
        api = _SecretsApi(secrets, **options)
        threading.Thread(target=api.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        servers.append(api)
        monkeypatch.setenv("MISTRAL_BASE_URL", api.url)
        monkeypatch.setenv("MISTRAL_API_KEY", _KEY)
        monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", "true")
        return api

    yield start
    for api in servers:
        api.server.shutdown()
        api.server.server_close()


class _Probe(BaseEnv):
    probe_token: Annotated[str | None, WorkspaceSecret()] = None
    probe_region: Annotated[str, WorkspaceSecret()] = "eu"
    probe_limit: Annotated[int, WorkspaceSecret()] = 10
    probe_model: Annotated[str, WorkspaceSecret()] = Field(
        default="small", validation_alias=AliasChoices("PROBE_MODEL", "PROBE_LEGACY_MODEL")
    )
    probe_local: str = "local"


def test_a_listed_secret_that_cannot_be_read_is_skipped(serve: Serve) -> None:
    api = serve({"PROBE_TOKEN": "from-workspace", "PROBE_LIMIT": "42"}, unreadable=frozenset({"PROBE_REGION"}))

    settings = _Probe(_env_file=None)
    requested = len(api.values_requested)
    _Probe(_env_file=None)

    assert (settings.probe_token, settings.probe_limit, settings.probe_region) == ("from-workspace", 42, "eu")
    assert len(api.values_requested) == requested


def test_a_key_that_cannot_read_values_raises(serve: Serve) -> None:
    serve({"PROBE_TOKEN": "from-workspace"}, values_status=403)

    with pytest.raises(WorkspaceSecretsForbiddenError, match="MISTRAL_SECRETS_ENABLED=false"):
        _Probe(_env_file=None)


def test_a_failed_listing_is_retried_after_a_pause(serve: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    api = serve({"PROBE_TOKEN": "from-workspace"}, status=503)

    assert _Probe(_env_file=None).probe_token is None
    assert _Probe(_env_file=None).probe_token is None
    assert len(api.requests) == 1

    api.status = 200
    monkeypatch.setattr("env._mistral_secrets._RETRY_AFTER_SECONDS", 0.0)

    assert _Probe(_env_file=None).probe_token == "from-workspace"


def test_an_unauthorized_key_loads_the_other_sources(serve: Serve, caplog: pytest.LogCaptureFixture) -> None:
    serve({"PROBE_TOKEN": "from-workspace"}, status=401)

    settings = _Probe(_env_file=None)

    assert settings.probe_token is None
    assert "workspace secrets" in caplog.text
    assert "test-key" not in caplog.text


@pytest.mark.parametrize(("key", "enabled"), [("", "true"), (_KEY, "false"), (_KEY, "")])
def test_no_key_or_not_opting_in_makes_no_request(
    serve: Serve, monkeypatch: pytest.MonkeyPatch, key: str, enabled: str
) -> None:
    api = serve({"PROBE_TOKEN": "from-workspace"})
    monkeypatch.setenv("MISTRAL_API_KEY", key)
    monkeypatch.setenv("MISTRAL_SECRETS_ENABLED", enabled)

    assert _Probe(_env_file=None).probe_token is None
    assert api.requests == []
