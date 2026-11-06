"""State and helpers shared by every udcli command group."""

from __future__ import annotations

import json
from datetime import datetime

import typer
from rich.console import Console

from . import checks, hfrepo
from .http import Api, ApiError

console = Console()
err = Console(stderr=True)

STATE: dict = {"api_url": None, "api_key": None}

CONTEXT = {"help_option_names": ["-h", "--help"]}

TAO = 1_000_000_000


def group(help: str) -> typer.Typer:
    """A command group: `udcli <group>` with no subcommand prints its help."""
    return typer.Typer(help=help, no_args_is_help=True, context_settings=CONTEXT)


def api(require_key: bool = True) -> Api:
    return Api(STATE["api_url"], STATE["api_key"], require_key=require_key)


def tao(rao: int) -> str:
    return f"{rao / TAO:.4f} TAO"


def local_time(iso: str | None) -> str:
    if not iso:
        return "-"
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def emit_json(data) -> None:
    console.print_json(json.dumps(data))


def pick_challenge(client: Api, challenge_id: str | None) -> dict:
    if challenge_id:
        return client.get(f"/v1/challenges/{challenge_id}")
    open_ = [c for c in client.get("/v1/challenges", params={"status": "active"}) if c["accepting_submissions"]]
    if len(open_) == 1:
        return client.get(f"/v1/challenges/{open_[0]['id']}")
    ids = ", ".join(c["id"] for c in open_) or "none"
    raise ApiError(400, f"pass --challenge (challenges accepting submissions: {ids})")


def submission_mode(ch: dict) -> str:
    return (ch.get("brain") or {}).get("submission_mode") or "hf"


def report(problems: list[str]) -> None:
    if problems:
        for p in problems:
            err.print(f"[red]x[/red] {p}")
        raise typer.Exit(1)
    console.print("[green]All checks passed.[/green]")


def hash_progress(path: str, done: int, total: int) -> None:
    console.print(f"  hashing {done}/{total} weights/{path}", markup=False, highlight=False)


def remote_problems(snapshot: hfrepo.RepoSnapshot, rules: dict, token: str | None) -> list[str]:
    cfg = None
    if rules.get("config_required_keys"):
        cfg = hfrepo.read_json_file(snapshot.repo, snapshot.commit_sha, rules.get("config_file", "config.json"), token)
    return checks.check([(f.path, f.size) for f in snapshot.files], rules, cfg)
