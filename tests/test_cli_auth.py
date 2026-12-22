"""--api-key / --api-url apply to every command, including when placed after it."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from unidroid_cli import cli, config, http


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    monkeypatch.delenv("UNIDROID_API_KEY", raising=False)
    monkeypatch.delenv("UNIDROID_API_URL", raising=False)
    seen: dict = {}

    def request(self, method, path, **kwargs):
        seen["method"] = method
        seen["path"] = path
        seen["key"] = self.key
        seen["base"] = self.base
        if path == "/v1/auth/me":
            return {"email": "a@b.test", "role": "user"}
        if path == "/v1/account/balance":
            return {"balance": {"amount": 0, "unit": "USD", "display": "$0.00"}, "unit": "USD"}
        return {}

    monkeypatch.setattr(http.Api, "request", request)
    monkeypatch.setattr(http.Api, "get", lambda self, path, **kwargs: request(self, "GET", path, **kwargs))
    return seen


def test_api_key_after_command(isolated):
    result = CliRunner().invoke(cli.app, ["auth", "whoami", "--api-key", "unidroid_other",
                                          "--api-url", "http://other.test"])
    assert result.exit_code == 0, result.output
    assert isolated["key"] == "unidroid_other"
    assert isolated["base"] == "http://other.test"
    assert "a@b.test" in result.output


def test_api_key_overrides_saved_login_then_next_command_uses_saved(isolated):
    config.save_credentials({"api_key": "unidroid_saved", "api_url": "http://saved.test"})
    runner = CliRunner()
    switched = runner.invoke(cli.app, ["auth", "keys", "delete", "7", "--yes", "--api-key", "unidroid_other"])
    assert switched.exit_code == 0, switched.output
    assert isolated["key"] == "unidroid_other"
    assert isolated["method"] == "DELETE"
    assert isolated["path"] == "/v1/account/api-keys/7"

    saved = runner.invoke(cli.app, ["auth", "whoami"])
    assert saved.exit_code == 0, saved.output
    assert isolated["key"] == "unidroid_saved"
    assert isolated["base"] == "http://saved.test"


def test_explicit_api_key_wins_over_env(isolated, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_API_KEY", "unidroid_env")
    monkeypatch.setenv("UNIDROID_API_URL", "http://env.test")
    result = CliRunner().invoke(cli.app, ["--api-url=http://flag.test", "account", "balance", "--api-key=unidroid_flag"])
    assert result.exit_code == 0, result.output
    assert isolated["key"] == "unidroid_flag"
    assert isolated["base"] == "http://flag.test"


def test_missing_api_key_value():
    result = CliRunner().invoke(cli.app, ["auth", "whoami", "--api-key"])
    assert result.exit_code != 0
    assert "requires a value" in result.output + str(result.exception)


def test_short_help_flag():
    runner = CliRunner()
    for args in (["-h"], ["account", "-h"], ["auth", "login", "-h"], ["auth", "keys", "-h"]):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        assert "Usage:" in result.output


def test_logged_out_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    monkeypatch.delenv("UNIDROID_API_KEY", raising=False)
    result = CliRunner().invoke(cli.app, ["account", "balance"])
    assert result.exit_code != 0
    assert "--api-key" in str(result.exception)
