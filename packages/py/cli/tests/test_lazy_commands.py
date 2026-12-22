"""`python -m cli <command>` imports only that command's module.

Command modules import their capabilities' packages, so importing every module on each run made a
deployment's pre-start (one process per step) outlive the api's health check. Each case runs the CLI
in a fresh interpreter over stand-in command modules, and reports which ones it imported.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

_COMMAND_MODULE = """import typer

app = typer.Typer()


@app.command(name="{command}")
def main() -> None:
    print("{command} ran")
"""

# Module name -> the command it defines. `legacy` is named unlike its command: it is found by
# looking through every module, as before.
_MODULES = {"fast_step": "fast-step", "slow_step": "slow-step", "legacy": "renamed"}

# A module whose app defines no command yet.
_EMPTY_MODULE = "import typer\n\napp = typer.Typer()\n"

_PROBE = """
import json, sys
import cli.commands
cli.commands.__path__[:] = [sys.argv[1]]
from typer.testing import CliRunner
from cli.main import app
result = CliRunner().invoke(app, sys.argv[2:])
loaded = sorted(m.removeprefix("cli.commands.") for m in sys.modules if m.startswith("cli.commands."))
print(json.dumps({"exit_code": result.exit_code, "output": result.output, "loaded": loaded}))
"""


@pytest.fixture
def commands_dir(tmp_path: Path) -> Path:
    for module_name, command in _MODULES.items():
        (tmp_path / f"{module_name}.py").write_text(_COMMAND_MODULE.format(command=command))
    (tmp_path / "empty.py").write_text(_EMPTY_MODULE)
    return tmp_path


def _run(commands_dir: Path, *args: str) -> dict:
    out = subprocess.run(
        [sys.executable, "-c", _PROBE, str(commands_dir), *args], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_command_imports_only_its_own_module(commands_dir: Path) -> None:
    run = _run(commands_dir, "fast-step")
    assert run["exit_code"] == 0
    assert "fast-step ran" in run["output"]
    assert run["loaded"] == ["fast_step"]


def test_a_command_named_unlike_its_module_still_runs(commands_dir: Path) -> None:
    run = _run(commands_dir, "renamed")
    assert run["exit_code"] == 0
    assert "renamed ran" in run["output"]


def test_help_lists_every_command(commands_dir: Path) -> None:
    run = _run(commands_dir, "--help")
    assert run["exit_code"] == 0
    for command in ("fast-step", "slow-step", "renamed"):
        assert command in run["output"]


def test_a_mistyped_command_fails_with_a_suggestion(commands_dir: Path) -> None:
    run = _run(commands_dir, "fast-stpe")
    assert run["exit_code"] == 2
    assert "Did you mean 'fast-step'?" in run["output"]


def test_a_module_without_a_command_is_no_such_command(commands_dir: Path) -> None:
    run = _run(commands_dir, "empty")
    assert run["exit_code"] == 2
    assert "No such command" in run["output"]


def test_a_command_has_no_completion_options(commands_dir: Path) -> None:
    # The CLI turns completion off (`add_completion=False`) for every command.
    run = _run(commands_dir, "fast-step", "--show-completion")
    assert run["exit_code"] == 2
    assert "No such option" in run["output"]
