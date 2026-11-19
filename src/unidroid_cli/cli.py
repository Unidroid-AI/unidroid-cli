"""udcli - the Unidroid command line."""

from __future__ import annotations

from typing import Optional

import click
import typer
from typer.core import TyperGroup

from . import __version__, agent, bench, dataset, hfrepo, wallet
from ._common import CONTEXT, STATE, console, err
from .commands import account, auth, challenge, submission, validator
from .commands import bench as bench_cmd
from .commands import dataset as dataset_cmd
from .commands.submission import docker_command
from .http import ApiError

__all__ = ["app", "console", "docker_command", "err", "main"]

_AUTH_FLAGS = {"--api-key": "api_key", "--api-url": "api_url"}


class _AuthGroup(TyperGroup):
    """Accept --api-key and --api-url anywhere, including after a subcommand."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if ctx.parent is None:
            STATE["api_url"] = None
            STATE["api_key"] = None
            args = _take_auth_flags(args)
        return super().parse_args(ctx, args)


def _take_auth_flags(args: list[str]) -> list[str]:
    cleaned: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        name = _AUTH_FLAGS.get(arg)
        if name is None:
            for flag, flag_name in _AUTH_FLAGS.items():
                prefix = flag + "="
                if arg.startswith(prefix):
                    STATE[flag_name] = arg[len(prefix):]
                    break
            else:
                cleaned.append(arg)
            i += 1
            continue
        if i + 1 >= len(args):
            raise click.UsageError(f"Option {arg!r} requires a value.")
        STATE[name] = args[i + 1]
        i += 2
    return cleaned


app = typer.Typer(cls=_AuthGroup, help="Unidroid: robotics model challenges on Bittensor.", no_args_is_help=True,
                  pretty_exceptions_enable=False, context_settings=CONTEXT)
app.add_typer(auth.app, name="auth")
app.add_typer(account.app, name="account")
app.add_typer(challenge.app, name="challenge")
app.add_typer(submission.app, name="submission")
app.add_typer(bench_cmd.app, name="bench")
app.add_typer(dataset_cmd.app, name="dataset")
app.add_typer(validator.app, name="validator")


@app.callback()
def _global(
    api_url: Optional[str] = typer.Option(
        None, "--api-url", envvar="UNIDROID_API_URL",
        help="API URL for this run. Can be placed on any command."),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", envvar="UNIDROID_API_KEY",
        help="API key for this run (unidroid_...). Use another account, or skip `udcli auth login`. "
             "Can be placed on any command."),
) -> None:
    # Explicit flags are applied in _AuthGroup before parsing. These values are the env vars
    # when the flags were omitted, and must not replace a flag already taken from the command.
    if api_url and not STATE["api_url"]:
        STATE["api_url"] = api_url
    if api_key and not STATE["api_key"]:
        STATE["api_key"] = api_key


@app.command()
def version() -> None:
    """Show the udcli version."""
    console.print(f"udcli {__version__}")


def main() -> None:
    try:
        app()
    except ApiError as exc:
        err.print(f"[red]Error:[/red] {exc.detail}")
        raise SystemExit(1) from None
    except (wallet.WalletError, bench.BenchError, dataset.DatasetError, hfrepo.HfRepoError) as exc:
        err.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1) from None
    except agent.AgentError as exc:
        for problem in exc.problems:
            err.print(f"[red]x[/red] {problem}", markup=True, highlight=False)
        raise SystemExit(1) from None
