"""State and helpers shared by every udcli command group."""

from __future__ import annotations

import json
from datetime import datetime

import typer
from rich.console import Console as RichConsole
from rich.table import Table as RichTable

from .http import Api, ApiError

STATE: dict = {"api_url": None, "api_key": None}

CONTEXT = {"help_option_names": ["-h", "--help"]}

TAO = 1_000_000_000


def _text_width(value: object) -> int:
    text = getattr(value, "plain", None)
    if text is None:
        text = "" if value is None else str(value)
    return max((len(line) for line in text.splitlines()), default=0)


class Table(RichTable):
    """Table that keeps the id column whole, so it can be copied into the next command."""

    def add_column(self, header="", *args, **kwargs) -> None:
        if header == "id":
            kwargs["no_wrap"] = True
        super().add_column(header, *args, **kwargs)

    def add_row(self, *renderables, **kwargs) -> None:
        super().add_row(*renderables, **kwargs)
        for column, cell in zip(self.columns, renderables):
            if column.header == "id":
                column.no_wrap = True
                column.min_width = max(column.min_width or 0, _text_width(column.header), _text_width(cell))


class Console(RichConsole):
    """Console that does not crop a table line when its id is wider than the terminal."""

    def print(self, *objects, **kwargs):
        if kwargs.get("soft_wrap") is None and any(isinstance(obj, Table) for obj in objects):
            kwargs["soft_wrap"] = True
        super().print(*objects, **kwargs)


console = Console()
err = Console(stderr=True)


def group(help: str) -> typer.Typer:
    """A command group: `udcli <group>` with no subcommand prints its help."""
    return typer.Typer(help=help, no_args_is_help=True, context_settings=CONTEXT)


def api(require_key: bool = True) -> Api:
    return Api(STATE["api_url"], STATE["api_key"], require_key=require_key)


YES = typer.Option(False, "--yes", "-y", help="Do not ask to confirm.")


def confirm(question: str, yes: bool) -> None:
    """Ask before something that cannot be undone; exits when the answer is no."""
    if not yes:
        typer.confirm(question, abort=True)


def tao(rao: int) -> str:
    return f"{rao / TAO:.4f} TAO"


USD = 1_000_000
SCALE = {"TAO": TAO, "USD": USD}


def money(view: dict | None, rao: int | None = None) -> str:
    """An amount as the server formats it ("$12.34"); older servers send only rao."""
    if isinstance(view, dict) and view.get("display"):
        return view["display"]
    return tao(rao or 0)


def amount(view: dict | None, rao: int | None = None) -> int:
    """Base units of an amount view (micro-dollars after the USD cutover), or the rao an older server sent."""
    if isinstance(view, dict) and "amount" in view:
        return int(view["amount"])
    return int(rao or 0)


def balance_unit(client: Api) -> str:
    """TAO before the platform's USD cutover, USD after: prices and fees are typed in it."""
    return client.get("/v1/account/balance").get("unit") or "TAO"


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


def report(problems: list[str]) -> None:
    if problems:
        for p in problems:
            err.print(f"[red]x[/red] {p}")
        raise typer.Exit(1)
    console.print("[green]All checks passed.[/green]")


def hash_progress(path: str, done: int, total: int) -> None:
    console.print(f"  hashing {done}/{total} weights/{path}", markup=False, highlight=False)
