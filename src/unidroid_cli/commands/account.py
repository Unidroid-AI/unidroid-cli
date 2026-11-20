"""udcli account: platform balance, deposits and coldkeys."""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote

import typer
from rich.table import Table

from .. import protocol, wallet
from .._common import YES, api, confirm, console, emit_json, group, local_time, tao

app = group("Balance, ledger, TAO deposits and registered coldkeys.")
coldkey_app = group("Coldkeys whose transfers credit your balance.")
app.add_typer(coldkey_app, name="coldkey")


@app.command("balance")
def account_balance() -> None:
    """Platform balance used for submission fees, plus how to deposit TAO."""
    data = api().get("/v1/account/balance")
    console.print(f"Balance: [bold]{tao(data['balance_rao'])}[/bold]")
    if not data.get("deposit_available"):
        console.print("Deposits are currently unavailable.")
        return
    console.print(f"Network: {data.get('network')}")
    console.print(f"Send TAO to: [bold]{data['platform_address']}[/bold]")
    if data.get("coldkeys"):
        console.print("From (registered coldkeys):")
        for ck in data["coldkeys"]:
            console.print(f"  {ck}")
    else:
        console.print("Register a coldkey first: [bold]udcli account coldkey register --wallet <name>[/bold]")
    for tier in data.get("bonus_tiers") or []:
        console.print(f"Bonus: deposit ≥ {tier['min_tao']} TAO → {tier['multiplier']}x credit")
    console.print("Then claim with the extrinsic id:")
    console.print("  udcli account claim <block-index>     # e.g. 9092713-0006")


@app.command("ledger")
def account_ledger(as_json: bool = typer.Option(False, "--json")) -> None:
    """Deposits, bonuses, fees and refunds."""
    rows = api().get("/v1/account/ledger")
    if as_json:
        return emit_json(rows)
    table = Table("time", "kind", "amount", "balance after", "note")
    for r in rows:
        table.add_row(local_time(r["created_at"]), r["kind"], tao(r["amount_rao"]),
                      tao(r.get("balance_after_rao", 0)), r["note"])
    console.print(table)


@app.command("claim")
def account_claim(reference: str = typer.Argument(..., help="Extrinsic id, e.g. 9092713-0006.")) -> None:
    """Credit one transfer from your coldkey to the platform address by extrinsic id."""
    data = api().post("/v1/account/deposits/claim", json={"reference": reference})
    _print_deposit_result(data)


def _print_deposit_result(data: dict) -> None:
    if data.get("confirmed"):
        msg = f"Credited {tao(data['credited_rao'])} from {data['confirmed']} transfer(s)"
        if data.get("bonus_rao"):
            msg += f" (incl. {tao(data['bonus_rao'])} bonus)"
        console.print(msg)
    elif data.get("message"):
        console.print(data["message"])
    else:
        console.print("No new deposits found")
    console.print(f"Balance: [bold]{tao(data['balance_rao'])}[/bold]")


# ------------------------------------------------------------------ coldkeys

@coldkey_app.command("list")
def coldkey_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """Coldkeys registered to this account."""
    rows = api().get("/v1/account/coldkeys")
    if as_json:
        return emit_json(rows)
    table = Table("coldkey", "registered")
    for r in rows:
        table.add_row(r["coldkey"], local_time(r.get("created_at")))
    console.print(table)


@coldkey_app.command("register")
def coldkey_register(
    wallet_name: str = typer.Option(..., "--wallet", help="Bittensor wallet name."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
) -> None:
    """Prove ownership of a coldkey (signs a one-time nonce) so its transfers credit your balance."""
    client = api()
    signer = wallet.coldkey_signer(wallet_name, wallet_path)
    nonce = client.get("/v1/account/coldkey/nonce")
    msg = protocol.coldkey_message(user_id=nonce["user_id"], coldkey=signer.ss58, nonce=nonce["nonce"])
    client.post("/v1/account/coldkeys", json={"coldkey": signer.ss58, "nonce": nonce["nonce"],
                                              "signature": signer.sign(msg)})
    console.print(f"[green]Coldkey {signer.ss58} registered.[/green]")


@coldkey_app.command("remove")
def coldkey_remove(
    coldkey: Optional[str] = typer.Argument(None, help="SS58 address to unregister."),
    wallet_name: Optional[str] = typer.Option(None, "--wallet", help="Bittensor wallet; uses its coldkey address."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
    yes: bool = YES,
) -> None:
    """Unregister a coldkey. Later transfers from it no longer credit this account."""
    if coldkey and wallet_name:
        raise typer.BadParameter("Pass the SS58 address or --wallet, not both.")
    ss58 = wallet.coldkey_address(wallet_name, wallet_path) if wallet_name else coldkey
    if not ss58:
        raise typer.BadParameter("Pass the coldkey SS58 address, or --wallet.")
    confirm(f"Unregister coldkey {ss58}? Its later transfers will not credit your balance.", yes)
    api().delete(f"/v1/account/coldkeys/{quote(ss58, safe='')}")
    console.print(f"[green]Coldkey {ss58} removed.[/green]")
