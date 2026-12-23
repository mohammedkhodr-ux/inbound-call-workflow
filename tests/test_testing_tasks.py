"""Behavioral tests for the testing NX targets and their backing ``tools/testing.sh``.

The invoke task module became ``tools/testing.sh`` (subcommand dispatch) plus a ``testing`` NX project
(``tasks/testing/project.json``). These pin the seams this capability owes the aggregated gate -- the
Python suite always runs, with as many pytest-xdist workers as ``PYTEST_WORKERS`` asks for, but the web
coverage ratchet skips rather than fails when there is no ``apps/web`` (a supported ``core + testing``
composition has none). The skip test drives the real shell in a synthetic tree, so it exercises the code
the app actually runs -- not a reimplementation of it.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TESTING_SH = REPO / "tools" / "testing.sh"
BASH = shutil.which("bash") or "/bin/bash"


def _run(subcommand: str, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, str(TESTING_SH), subcommand],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
    )


def _pytest_argv(tmp_path: Path, subcommand: str, **env: str) -> list[str]:
    # A stand-in tools/uv.sh that prints the command it was asked to run instead of running it, and a
    # stand-in coverage gate, since no run wrote a report.
    (tmp_path / "tools").mkdir(exist_ok=True)
    (tmp_path / "tools" / "uv.sh").write_text('echo "$@"\n')
    (tmp_path / "tools" / "coverage-gate.sh").write_text("exit 0\n")
    base = {k: v for k, v in os.environ.items() if k != "PYTEST_WORKERS"}
    result = _run(subcommand, tmp_path, env={**base, **env})
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def test_web_coverage_skips_without_a_web_app(tmp_path) -> None:
    # A `core + testing` app: no apps/web. The web ratchet must skip explicitly and exit 0 -- issuing
    # no bun/coverage-gate command -- rather than fail when the aggregated `check` runs it.
    result = _run("test-web-cov", tmp_path)
    assert result.returncode == 0, result.stderr
    assert "SKIPPED test-web-cov" in result.stdout


# The runners pass `-n` on the command line, which beats PYTEST_ADDOPTS and pytest.ini, so a shared
# host lowers it through PYTEST_WORKERS; unset, both spread over every CPU.
@pytest.mark.parametrize("subcommand", ["test", "test-cov"])
@pytest.mark.parametrize(("env", "workers"), [({}, "auto"), ({"PYTEST_WORKERS": "1"}, "1")])
def test_python_runners_take_their_worker_count_from_pytest_workers(
    tmp_path, subcommand: str, env: dict[str, str], workers: str
) -> None:
    argv = _pytest_argv(tmp_path, subcommand, **env)
    assert argv.count("-n") == 1
    assert argv[argv.index("-n") + 1] == workers


def test_coverage_measures_the_python_roots_that_exist(tmp_path) -> None:
    # Coverage follows the workspace layout, not a fixed list: a root whose capability is not
    # installed is never named (the old list gave "Module packages/py/evals/src was never imported"),
    # and a package the app adds is measured without editing any config.
    for root in ("packages/py/utils/src", "packages/py/mine/src", "apps/api/src", "apps/web/src"):
        (tmp_path / root).mkdir(parents=True)
    (tmp_path / "packages/py/testing").mkdir(parents=True)
    (tmp_path / "apps/api/pyproject.toml").write_text("")

    result = _run("cov-sources", tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "--cov=packages/py/mine/src",
        "--cov=packages/py/utils/src",
        "--cov=apps/api/src",
    ]


def test_the_web_gate_counts_only_the_suites_own_source(tmp_path) -> None:
    # bun's lcov lists every file the tests load. A workspace library reached through `../../`
    # (a `packages/ts/*` member) has its own tests and must not decide
    # the web app's number: here it would drag 3/4 own lines (75%) down to 3/12 (25%).
    lcov = tmp_path / "lcov.info"
    lcov.write_text(
        "SF:src/own.ts\nDA:1,1\nDA:2,1\nDA:3,1\nDA:4,0\nend_of_record\n"
        "SF:../../packages/ts/some-lib/src/parse.ts\n" + "".join(f"DA:{n},0\n" for n in range(1, 9)) + "end_of_record\n"
    )

    result = subprocess.run(
        [BASH, str(REPO / "tools" / "coverage-gate.sh"), str(lcov), "56"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "3/4 lines covered (75.00%)" in result.stdout
    assert "not gating 8 lines" in result.stdout


def test_xdist_auto_workers_is_capped_on_high_core_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("testing_root_conftest", REPO / "conftest.py")
    assert spec is not None and spec.loader is not None
    root_conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(root_conftest)

    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 96)
    assert root_conftest.pytest_xdist_auto_num_workers(None) == root_conftest.MAX_XDIST_WORKERS

    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    assert root_conftest.pytest_xdist_auto_num_workers(None) == 4

    monkeypatch.setattr(os, "cpu_count", lambda: None)
    assert root_conftest.pytest_xdist_auto_num_workers(None) == 1

    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    monkeypatch.setattr(os, "cpu_count", lambda: 96)
    assert root_conftest.pytest_xdist_auto_num_workers(None) is None
