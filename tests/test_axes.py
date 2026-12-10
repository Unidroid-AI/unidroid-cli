"""Per-axis results in `submission show` and `challenge leaderboard --axis`."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from unidroid_cli import cli
from unidroid_cli.commands import challenge, submission


def stats(episodes: int, successes: int) -> dict:
    rate = successes / episodes
    return {"episodes": episodes, "successes": successes, "success_rate": rate, "ci_low": rate - 0.2,
            "ci_high": min(1.0, rate + 0.2)}


BLOCK = {"version": 1, "min_episodes": 10, "validators": 2, "overall": stats(60, 35),
         "by_axis": {"horizon": {"single": stats(30, 22), "multi": stats(30, 13)}}}


class FakeApi:
    def __init__(self, replies: dict[str, object]):
        self.replies, self.calls = replies, []

    def get(self, path: str, **kwargs):
        self.calls.append((path, kwargs.get("params")))
        return self.replies[path]


def run(monkeypatch: pytest.MonkeyPatch, module, replies: dict, args: list[str]):
    fake = FakeApi(replies)
    monkeypatch.setattr(module, "api", lambda require_key=True: fake)
    monkeypatch.setattr(module.console, "width", 220)
    monkeypatch.setattr(module.console, "height", 50)  # rich ignores the width alone when it has no terminal
    result = CliRunner().invoke(cli.app, args)
    return result, fake


def board(with_axis: bool = True) -> dict:
    row = {"rank": 1, "submission_id": 7, "hotkey": "5Fabcdefghijkl", "hf_repo": "a/b", "commit_sha": "0123456789",
           "score": 0.6, "validators": 2, "submitted_at": "2026-12-01T00:00:00Z"}
    if with_axis:
        row["axis"] = {"single": {"success_rate": 0.73, "ci_low": 0.56, "ci_high": 0.86, "episodes": 30},
                       "multi": {"success_rate": 0.43, "ci_low": 0.27, "ci_high": 0.61, "episodes": 30}}
        row["axis_rank"] = 1
    return {"challenge_id": "c", "phase": "public", "rows": [row],
            "axes_available": {"horizon": ["multi", "single"]} if with_axis else {}}


def test_leaderboard_axis_adds_a_column_per_level(monkeypatch):
    result, fake = run(monkeypatch, challenge, {"/v1/challenges/c/leaderboard": board()},
                       ["challenge", "leaderboard", "c", "--axis", "horizon", "--level", "multi"])
    assert result.exit_code == 0, result.output
    assert fake.calls == [("/v1/challenges/c/leaderboard", {"axis": "horizon", "level": "multi"})]
    assert "horizon:single" in result.output and "73% (56%-86%)" in result.output
    assert "by multi" in result.output and "unchanged" in result.output


def test_leaderboard_without_axis_is_as_before(monkeypatch):
    result, fake = run(monkeypatch, challenge, {"/v1/challenges/c/leaderboard": board(False)},
                       ["challenge", "leaderboard", "c"])
    assert result.exit_code == 0 and fake.calls == [("/v1/challenges/c/leaderboard", None)]
    assert "horizon" not in result.output and "0.6000" in result.output


def test_leaderboard_axis_with_nothing_reported_says_so(monkeypatch):
    result, _ = run(monkeypatch, challenge, {"/v1/challenges/c/leaderboard": board(False)},
                    ["challenge", "leaderboard", "c", "--axis", "horizon"])
    assert result.exit_code == 0 and "No horizon results" in result.output


@pytest.mark.parametrize("args", [["--axis", "nope"], ["--level", "multi"]])
def test_leaderboard_rejects_bad_options(monkeypatch, args):
    result, fake = run(monkeypatch, challenge, {}, ["challenge", "leaderboard", "c", *args])
    assert result.exit_code != 0 and fake.calls == []


def test_leaderboard_json_is_passed_through(monkeypatch):
    result, _ = run(monkeypatch, challenge, {"/v1/challenges/c/leaderboard": board()},
                    ["challenge", "leaderboard", "c", "--axis", "horizon", "--json"])
    assert json.loads(result.output)["axes_available"] == {"horizon": ["multi", "single"]}


def detail(axes: dict | None, visible: bool = True) -> dict:
    result = {"hotkey": "5Gvalidator0000", "uid": 3, "name": "v", "status": "scored", "score": 0.6, "error": "",
              "created_at": "2026-12-01T00:00:00Z", "config_sha256": "x", "evaluator": None,
              "metrics": {"success_rate": 0.6, "episodes": 60}}
    return {"id": 7, "hf_repo": "a/b", "commit_sha": "0123456789abc", "evaluation": {
        "challenge_id": "c", "counted": {"state": "counted", "detail": ""}, "note": "",
        "phases": [{"phase": "public", "current": False, "detail_visible": visible, "config_sha256": "x",
                    "rank": 1, "score": 0.6, "validators": 2, "pending_validators": 0, "axes": axes,
                    "results": [result]}]}}


def test_submission_show_prints_the_axis_tables(monkeypatch):
    result, _ = run(monkeypatch, submission, {"/v1/submissions/7": detail(BLOCK)}, ["submission", "show", "7"])
    assert result.exit_code == 0, result.output
    assert "By axis (2 validator(s)" in result.output and "not part of the score" in result.output
    assert "single" in result.output and "73%" in result.output and "22/30" in result.output


def test_submission_show_without_axes_is_unchanged(monkeypatch):
    result, _ = run(monkeypatch, submission, {"/v1/submissions/7": detail(None)}, ["submission", "show", "7"])
    assert result.exit_code == 0 and "By axis" not in result.output
