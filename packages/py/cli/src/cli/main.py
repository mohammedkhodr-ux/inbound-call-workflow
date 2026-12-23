"""The generated app's command-line entry point.

`cli` is a Typer application whose command modules each define a `typer.Typer()` app. Every module
under `cli.commands` is exposed at the top level, so a command is invoked as `python -m cli <command>`.
Logging is configured once in the application callback.

Command modules are imported lazily. Each one imports its own capability's packages (agents,
workflows, evals, guardrails), and importing all of them on every start made each `python -m cli`
process take seconds, ~18 s on a small Mistral Apps instance: a deployment's pre-start, which runs
one process per step, then outlived the api's health check. `python -m cli <command>` imports only
the module named after the command (`<command>` with `-` read as `_`) when that module defines the
command; otherwise, and to list the commands (`--help`), it imports every module, as before.
"""

from __future__ import annotations

import importlib
import pkgutil
from functools import cache
from typing import TYPE_CHECKING

import typer
from env.logging import env as logging_env
from typer.core import TyperGroup
from typer.main import get_group
from utils.logging import configure_logging

from cli import commands as _commands

if TYPE_CHECKING:
    # Typer's vendored Click, for annotations only: nothing imports it at run time.
    from typer import _click


@cache
def _module_names() -> tuple[str, ...]:
    return tuple(info.name for info in pkgutil.iter_modules(_commands.__path__))


def _mount(module_names: tuple[str, ...]) -> TyperGroup:
    # These modules' apps mounted at the top level with `add_typer`, as the CLI mounted every module
    # before it was lazy: the same commands, without completion options.
    mounted = typer.Typer()
    for module_name in module_names:
        mounted.add_typer(importlib.import_module(f"{_commands.__name__}.{module_name}").app)
    return get_group(mounted)


@cache
def _every_command() -> dict[str, _click.Command]:
    # Built once per process: listing the commands and resolving an unknown one share it.
    return dict(_mount(_module_names()).commands)


class _LazyCommands(TyperGroup):
    """Imports the module of the command that runs, not every command module.

    `commands` fills as commands resolve: with the module named after the command first, then with
    every module when that one does not define it (which also feeds "Did you mean" suggestions).
    """

    def list_commands(self, ctx: _click.Context) -> list[str]:
        self.commands = dict(_every_command())
        return super().list_commands(ctx)

    def get_command(self, ctx: _click.Context, cmd_name: str) -> _click.Command | None:
        module_name = cmd_name.replace("-", "_")
        if cmd_name not in self.commands and module_name in _module_names():
            self.commands.update(_mount((module_name,)).commands)
        if cmd_name not in self.commands:
            self.commands = dict(_every_command())
        return self.commands.get(cmd_name)


app = typer.Typer(
    cls=_LazyCommands,
    add_completion=False,
    no_args_is_help=True,
    help="Operational commands for this app, contributed by its installed capabilities.",
)


@app.callback()
def _configure() -> None:
    # Runs before every command (Click skips it for `--help`), so each command inherits one logging
    # setup instead of repeating it.
    configure_logging(log_level=logging_env.log_level, log_format=logging_env.log_format)
