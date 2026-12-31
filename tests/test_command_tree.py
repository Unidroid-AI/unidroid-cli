"""The command layout: every group documented, and `-h` everywhere."""

from __future__ import annotations

import click
import typer
from typer.testing import CliRunner

from unidroid_cli import cli

GROUPS = {
    "auth": {"login", "logout", "whoami", "keys", "hf"},
    "account": {"balance", "deposit", "deposits", "fund", "ledger", "link-hotkey", "hotkeys", "unlink-hotkey"},
    "challenge": {"list", "show", "leaderboard"},
    "submission": {"init", "hash", "push", "check", "submit", "resume", "list", "show"},
    "bench": {"list", "info", "download", "upload", "check", "link", "link-local", "verify", "status", "cache"},
    "dataset": {"list", "info", "mine", "buy", "download", "upload", "media", "uploads", "discard", "set-price", "edit",
                "pending", "approve", "reject", "archive", "restore", "sell", "stop-selling", "versions", "add-version",
                "publish-version"},
    "validator": {"pending", "fetch"},
}


def _root() -> click.Group:
    return typer.main.get_command(cli.app)


def _walk(cmd: click.Command, path: tuple[str, ...] = ()):
    yield path, cmd
    if isinstance(cmd, click.Group):
        for name, sub in cmd.commands.items():
            yield from _walk(sub, path + (name,))


def test_top_level_is_groups_plus_version():
    assert set(_root().commands) == set(GROUPS) | {"version"}


def test_group_commands():
    root = _root()
    for name, commands in GROUPS.items():
        assert set(root.commands[name].commands) == commands, name


def test_every_group_has_help_and_shows_it_without_args():
    runner = CliRunner()
    for path, cmd in _walk(_root()):
        if not path:
            continue
        assert cmd.help, f"udcli {' '.join(path)} has no help"
        if isinstance(cmd, click.Group):
            assert cmd.no_args_is_help, path
            result = runner.invoke(cli.app, list(path))
            assert "Usage:" in result.output, path


def test_short_help_flag_everywhere():
    runner = CliRunner()
    for path, _ in _walk(_root()):
        result = runner.invoke(cli.app, [*path, "-h"])
        assert result.exit_code == 0, (path, result.output)
        assert "Usage:" in result.output, path
