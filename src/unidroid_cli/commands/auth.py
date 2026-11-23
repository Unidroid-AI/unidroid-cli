"""udcli auth: log in, API keys and the Hugging Face read token."""

from __future__ import annotations

from typing import Optional

import typer
from rich.table import Table

from .. import config
from .._common import STATE, YES, api, confirm, console, group, local_time
from ..http import Api, ApiError

app = group("Log in and out, see who you are, manage API keys and your Hugging Face read token.")
keys_app = group("API keys for udcli and scripts.")
hf_app = group("Hugging Face read token the platform and validators use to download your model.")
app.add_typer(keys_app, name="keys")
app.add_typer(hf_app, name="hf")


@app.command()
def login(key: Optional[str] = typer.Option(None, "--key", help="API key (unidroid_...); prompted if omitted.")) -> None:
    """Store an API key created at unidroid.ai/account/api-keys."""
    key = key or STATE["api_key"] or typer.prompt("API key", hide_input=True)
    if not key.startswith("unidroid_"):
        raise ApiError(400, "API keys start with 'unidroid_'")
    me = Api(STATE["api_url"], key).get("/v1/auth/me")
    data = {"api_key": key}
    if STATE["api_url"]:
        data["api_url"] = STATE["api_url"]
    path = config.save_credentials(data)
    console.print(f"[green]Logged in[/green] as {me['email']} ({me['role']}). Saved to {path}")


@app.command()
def logout() -> None:
    """Forget stored credentials."""
    config.clear_credentials()
    console.print("Logged out.")


def _print_account(me: dict, coldkeys: list | None = None) -> None:
    """Labeled account summary, in the same shape as npcli account whoami."""
    console.print("[bold]Current user[/bold]")
    lines: list[tuple[str, str | None]] = [
        ("Name", me.get("fullname")),
        ("Email", me.get("email")),
        ("Role", me.get("role")),
        ("Status", me.get("status")),
    ]
    if me.get("auth"):
        lines.append(("Auth", me["auth"]))
    if me.get("email_verified") is not None:
        lines.append(("Email verified", "yes" if me["email_verified"] else "no"))
    if me.get("created_at"):
        lines.append(("Joined", local_time(me["created_at"])))
    for label, key in (("GitHub", "github_url"), ("Discord", "discord_handle"), ("Website", "website_url")):
        if me.get(key):
            lines.append((label, me[key]))
    for label, value in lines:
        if value:
            console.print(f"  {label}: {value}")
    hotkeys = me.get("hotkeys") or []
    if hotkeys:
        console.print("  Validator hotkeys:")
        for hk in hotkeys:
            console.print(f"    {hk}")
    if coldkeys is not None:
        if coldkeys:
            console.print("  Coldkeys:")
            for row in coldkeys:
                console.print(f"    {row['coldkey'] if isinstance(row, dict) else row}")
        else:
            console.print("  Coldkeys: none")


@app.command()
def whoami() -> None:
    """Show the authenticated account."""
    client = api()
    me = client.get("/v1/auth/me")
    coldkeys = None
    try:
        listed = client.get("/v1/account/coldkeys")
    except ApiError as exc:
        if exc.status not in (401, 403):
            raise
    else:
        if isinstance(listed, list):
            coldkeys = listed
    _print_account(me, coldkeys)


# ------------------------------------------------------------------ API keys

@keys_app.command("list")
def keys_list() -> None:
    """Your API keys and whether they are revoked."""
    table = Table("id", "name", "prefix", "created", "expires", "revoked")
    for k in api().get("/v1/account/api-keys"):
        table.add_row(str(k["id"]), k["name"], k["prefix"] + "...",
                      local_time(k["created_at"]), local_time(k["expires_at"]), "yes" if k["revoked"] else "")
    console.print(table)


@keys_app.command("create")
def keys_create(name: str = typer.Option(...),
                expires_in_days: Optional[int] = typer.Option(None)) -> None:
    """Create a key. It is shown once."""
    key = api().post("/v1/account/api-keys", json={"name": name, "expires_in_days": expires_in_days})
    console.print(f"[green]Created[/green] {key['name']}:\n{key['key']}\n"
                  "[yellow]Store it now; it cannot be shown again.[/yellow]")


@keys_app.command("revoke")
def keys_revoke(key_id: int) -> None:
    """Stop a key from authenticating. It stays in the list until deleted."""
    api().post(f"/v1/account/api-keys/{key_id}/revoke")
    console.print(f"Revoked API key {key_id}.")


@keys_app.command("delete")
def keys_delete(key_id: int, yes: bool = YES) -> None:
    """Revoke a key if it is still active, then remove it."""
    confirm(f"Delete API key {key_id}? Anything using it stops working.", yes)
    api().delete(f"/v1/account/api-keys/{key_id}")
    console.print(f"Deleted API key {key_id}.")


# ------------------------------------------------------------------ Hugging Face read token

@hf_app.command("set")
def hf_set(token: Optional[str] = typer.Option(None, "--token", help="Prompted (hidden) if omitted.")) -> None:
    """Save a Hugging Face read token. Use a fine-grained, read-only token scoped to your submitted repos:
    it is passed to validators so they can download your model at the pinned commit."""
    token = token or typer.prompt("Hugging Face read token", hide_input=True)
    data = api().put("/v1/account/hf-token", json={"token": token})
    console.print(f"[green]Saved[/green] token for Hugging Face user {data['hf_username']}.")


@hf_app.command("status")
def hf_status() -> None:
    """Whether a token is saved, and for which Hugging Face user."""
    data = api().get("/v1/account/hf-token")
    if data["set"]:
        console.print(f"Token set for {data['hf_username']} (updated {local_time(data['updated_at'])}).")
    else:
        console.print("No token saved (only public repos can be submitted).")


@hf_app.command("remove")
def hf_remove() -> None:
    """Delete the saved token."""
    api().delete("/v1/account/hf-token")
    console.print("Hugging Face token removed.")
