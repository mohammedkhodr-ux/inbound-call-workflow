"""The composed environment must cover every Python setting.

A setting is declared in one of two committed places. Capability ``envVars`` are the source of the
generated ``.env``: the app's committed ``.mistral`` ledger records which capabilities are installed
and commits their registry descriptor, so the capability half is read from there. The app's own
settings, which no capability owns, are declared in the committed ``.env.example``. A settings field
declared in neither is invisible to whoever configures a deployment, so compare the installed
settings models with those declarations rather than maintaining another hand-written catalogue.

``.env.example`` only declares names. Nothing loads it at runtime: an app-owned default lives on its
settings field, which pydantic applies wherever the variable is unset, so there is one copy of it. A
value in ``.env.example`` would be a second copy that nothing reads, so the contract rejects one.

Both declarations are committed, so the declaration check gives the same answer locally and in a
fresh clone (CI). The loadability check uses what the runtime reads: the gitignored ``.env`` where
the CLI generated one, otherwise the capability values ``mistral apps init`` would write.
"""

import json
import os
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENV = _REPO_ROOT / ".env"
_APP_ENV = _REPO_ROOT / ".env.example"
_LEDGER = _REPO_ROOT / ".mistral"
_ASSIGNMENT = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
_PLACEHOLDER = re.compile(r"\{\{\s*(env:)?([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_NO_RECORD = "neither the .mistral ledger nor a generated .env records the installed capabilities' envVars"


def _dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    return {
        match.group(1): match.group(2)
        for line in path.read_text().splitlines()
        if (match := _ASSIGNMENT.match(line.strip()))
    }


def _render(value: str, app_name: str) -> str:
    """Expand the placeholders `mistral apps init` interpolates into an envVars value."""

    def expand(match: re.Match[str]) -> str:
        if match.group(1):
            return os.environ.get(match.group(2), "")
        return app_name if match.group(2) == "app_name" else match.group(0)

    return _PLACEHOLDER.sub(expand, value)


def _package_descriptor(registry_id: str) -> Path | None:
    """The committed descriptor of a package (npm) registry, which has no subtree, or None.

    The CLI commits it under `.mistral/snapshots/<registry-id>/`. Older CLIs committed it under the
    legacy `.mistral/cache/<key>/`, keyed by a hash that is the CLI's own business, so the legacy
    entry is found by the registry id its descriptor carries; that fallback goes once no supported
    CLI predates the snapshots layout (mistralai/dashboard#94378). A registry has at most one
    committed descriptor: several fail rather than guess which is current. That covers each state
    the CLI refuses (a snapshot in both places) or asks to clean up (a leftover legacy entry for the
    same registry).
    """
    snapshot = _LEDGER / "snapshots" / registry_id / "registry.json"
    candidates = [snapshot] if snapshot.is_file() else []
    candidates += [
        path
        for path in sorted((_LEDGER / "cache").glob("*/registry.json"))
        if json.loads(path.read_text()).get("id") == registry_id
    ]
    if len(candidates) > 1:
        pytest.fail(
            f"several committed descriptors describe registry {registry_id!r}, so the current one is unknown; "
            "keep the one the app was built against (usually the .mistral/snapshots one) and delete the rest: "
            + ", ".join(str(path.relative_to(_REPO_ROOT)) for path in candidates)
        )
    return candidates[0] if candidates else None


def _descriptors() -> dict[str, Path]:
    """The committed descriptor of each registry the ledger names in `registries.json`.

    A git registry vendors its whole repository under `subtreePrefix`; a package (npm) registry has
    no subtree, and the CLI commits the descriptor it resolved under `.mistral` (`_package_descriptor`).
    A descriptor for a registry the ledger no longer names is never read.
    """
    found: dict[str, Path] = {}
    registries_path = _LEDGER / "registries.json"
    if not registries_path.is_file():
        return found
    for registry in json.loads(registries_path.read_text()).get("registries", []):
        acquisition = registry.get("acquisition", {})
        prefix, descriptor = acquisition.get("subtreePrefix"), acquisition.get("descriptorPath")
        if prefix and descriptor:
            if (_REPO_ROOT / prefix / descriptor).is_file():
                found[registry["id"]] = _REPO_ROOT / prefix / descriptor
        elif (package := _package_descriptor(registry["id"])) is not None:
            found[registry["id"]] = package
    return found


def _capability_env_vars() -> dict[str, str] | None:
    """The envVars of every installed capability, rendered as `mistral apps init` writes them.

    Read from the committed ledger (`.mistral/capabilities.json`) and the registry descriptors it
    commits, so they are known in a fresh clone. None only when the app has no ledger at all: a
    ledger naming a capability no committed descriptor resolves fails, rather than letting a local
    `.env` stand in for it.
    """
    installed_path = _LEDGER / "capabilities.json"
    if not installed_path.is_file():
        return None
    by_id: dict[str, dict[str, str]] = {}
    for registry_id, path in _descriptors().items():
        for capability in json.loads(path.read_text()).get("capabilities", []):
            by_id[f"{registry_id}/{capability['kind']}/{capability['id']}"] = capability.get("envVars", {})
    installed = [entry["capability"] for entry in json.loads(installed_path.read_text()).get("installed", [])]
    unresolved = sorted(capability for capability in installed if capability not in by_id)
    if unresolved:
        pytest.fail(
            "the .mistral ledger installs capabilities that no committed registry descriptor "
            "(.mistral/repositories/<registry>/registry.json, .mistral/snapshots/<registry-id>/registry.json "
            "or the legacy .mistral/cache/*/registry.json) "
            "declares, so their envVars are unknown: " + ", ".join(unresolved)
        )
    package = _REPO_ROOT / "package.json"
    app_name = json.loads(package.read_text()).get("name", "app") if package.is_file() else "app"
    # The CLI merges envVars first-wins, so a name declared twice keeps its first declaration.
    merged: dict[str, str] = {}
    for capability in installed:
        for name, value in by_id[capability].items():
            merged.setdefault(name, _render(value, app_name))
    return merged


def _declared_names() -> set[str]:
    """Every variable the app declares: its installed capabilities' envVars and `.env.example`."""
    capability = _capability_env_vars()
    if capability is None:
        # No ledger (an app assembled by hand): the generated `.env` is the only capability record.
        if not _ENV.is_file():
            pytest.skip(_NO_RECORD)
        capability = _dotenv(_ENV)
    return set(capability) | set(_dotenv(_APP_ENV))


def _runtime_values() -> dict[str, str]:
    """What the settings classes load: `.env` where generated, else what init would write there."""
    if _ENV.is_file():
        return _dotenv(_ENV)
    capability = _capability_env_vars()
    if capability is None:
        pytest.skip(_NO_RECORD)
    return capability


@pytest.fixture
def app_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway app root: a committed ledger with one installed capability, and no `.env`."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(module, "_ENV", tmp_path / ".env")
    monkeypatch.setattr(module, "_APP_ENV", tmp_path / ".env.example")
    monkeypatch.setattr(module, "_LEDGER", tmp_path / ".mistral")
    monkeypatch.setenv("USER", "ada")
    subtree = tmp_path / ".mistral" / "repositories" / "reg"
    subtree.mkdir(parents=True)
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo"}))
    capabilities = [
        {"kind": "base", "id": "core", "envVars": {"LOG_LEVEL": "INFO", "APP_NAME": "{{app_name}}"}},
        {"kind": "backend", "id": "workflows", "envVars": {"DEPLOYMENT_NAME": "d-{{app_name}}-{{env:USER}}"}},
    ]
    (subtree / "registry.json").write_text(json.dumps({"id": "reg", "capabilities": capabilities}))
    acquisition = {"descriptorPath": "registry.json", "subtreePrefix": ".mistral/repositories/reg"}
    (tmp_path / ".mistral" / "registries.json").write_text(
        json.dumps({"registries": [{"id": "reg", "acquisition": acquisition}]})
    )
    (tmp_path / ".mistral" / "capabilities.json").write_text(
        json.dumps({"installed": [{"capability": "reg/base/core"}]})
    )
    (tmp_path / ".env.example").write_text("# the app's own\nMY_FEATURE_MODEL=\n")
    return tmp_path


def test_a_fresh_clone_reads_the_capability_declarations_from_the_committed_ledger(app_root: Path) -> None:
    assert _declared_names() == {"LOG_LEVEL", "APP_NAME", "MY_FEATURE_MODEL"}
    assert _runtime_values() == {"LOG_LEVEL": "INFO", "APP_NAME": "demo"}


def test_a_name_only_in_the_local_env_is_not_a_declaration(app_root: Path) -> None:
    """Otherwise the contract would pass on the developer's machine and fail in CI."""
    (app_root / ".env").write_text("LOG_LEVEL=DEBUG\nAPP_NAME=demo\nONLY_HERE=1\n")

    assert "ONLY_HERE" not in _declared_names()
