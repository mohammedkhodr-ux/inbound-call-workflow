"""The CLI must expose exactly one command per vendored command module.

The expected command set is derived from modules on disk, including the valid empty set. Each module
ships one Typer app (`app`) that `cli.main` resolves when its command runs; a module the CLI failed to
expose would be a command that silently vanishes. These checks pin the discovery contract.
"""

import pkgutil

from cli import commands as commands_pkg
from cli.main import app
from typer import Context
from typer.core import TyperGroup
from typer.main import get_command

_MODULES = sorted(info.name for info in pkgutil.iter_modules(commands_pkg.__path__))


def test_cli_exposes_one_command_per_module() -> None:
    # Command names use module stems with underscores rendered as hyphens.
    group = get_command(app)
    assert isinstance(group, TyperGroup)
    with Context(group) as ctx:
        exposed = sorted(group.list_commands(ctx))
        assert exposed == sorted(name.replace("_", "-") for name in _MODULES)
        # Each listed command resolves to its module's command, under the same name.
        for name in exposed:
            command = group.get_command(ctx, name)
            assert command is not None
            assert command.name == name
