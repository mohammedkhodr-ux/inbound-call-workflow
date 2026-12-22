---
name: capability-cli
description: Add or change an operational command of the app's `python -m cli` (an import, a sync, a deployment init step).
---

`packages/py/cli` is the app's command line. Run a command with
`bash tools/uv.sh run --all-packages python -m cli <command>`; `python -m cli --help` lists them.

- A command is one module, `packages/py/cli/src/cli/commands/<name>.py`, that defines
  `app = typer.Typer()` with a single `@app.command(name="<name>")`, `<name>` being the module
  name with `_` written `-`. `cli.main` finds every module there: there is nothing to register.
  `python -m cli <name>` imports only the module named after `<name>`, so keep that naming: a
  differently named module makes every run of its command import every module.
- Put async work in a sync command that calls `asyncio.run(...)`. Do not configure logging or add an
  `if __name__ == "__main__":` block: the CLI's callback configures logging once.
- Import what the command needs from the workspace packages; never add an optional capability's
  member to `packages/py/cli/pyproject.toml`, or the lock fails in an app without it.
- A deployment init step marks its module `INIT_STEP = True`, is idempotent, and is declared where
  it runs: the Compose init chain (`deploy/compose/README.md`) and the Helm init chart
  (`deploy/helm/README.md`) when those are installed.
- `packages/py/cli/tests/test_commands.py` checks that each module is exposed as one command.
