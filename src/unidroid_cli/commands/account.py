"""udcli account: the balance, adding funds (TAO, SN131 gamma, USDC on Base) and the ledger."""

from __future__ import annotations

import time
from typing import Optional

import typer

from .. import funding, wallet
from .._common import YES, Table, api, confirm, console, emit_json, group, local_time, money
from ..http import Api

app = group("Balance, adding funds (TAO, gamma, USDC) and the ledger.")

NETWORKS = {"bittensor": "Bittensor", "base": "Base (chain 8453)"}


def _label(a: dict) -> str:
    if a["asset"].startswith("GAMMA"):
        return f"Gamma (subnet {a['asset'][5:]})"
    return {"TAO": "TAO", "USDC": "USDC on Base"}.get(a["asset"], a["asset"])


@app.command("balance")
def account_balance(as_json: bool = typer.Option(False, "--json")) -> None:
    """Your balance. It pays submission fees and dataset purchases."""
    data = api().get("/v1/account/balance")
    if as_json:
        return emit_json(data)
    console.print(f"Balance: [bold]{money(data.get('balance'))}[/bold]")
    console.print("Add funds with TAO, subnet 131 gamma or USDC on Base: [bold]udcli account deposit[/bold]")


@app.command("deposit")
def account_deposit(as_json: bool = typer.Option(False, "--json")) -> None:
    """Your deposit addresses and how to send each asset. Everything is credited to your balance in USD."""
    data = api().get("/v1/account/deposit-info")
    if as_json:
        return emit_json(data)
    if not data["assets"]:
        console.print("Deposits are not open yet.")
        return
    for a in data["assets"]:
        test = "  [yellow](test mode: recorded, not credited)[/yellow]" if a.get("mode") == "record" else ""
        console.print(f"\n[bold]{_label(a)}[/bold] on {NETWORKS.get(a['network'], a['network'])}{test}")
        console.print(f"  address  {a['address']}", markup=False, highlight=False, soft_wrap=True)
        for line in a["instructions"]:
            console.print(f"  - {line.replace('`', '')}", markup=False, highlight=False)
        if a.get("haircut_bps"):
            console.print(f"  credited less {a['haircut_bps'] / 100:.2f}%")
    minimum, waiting = data.get("minimum"), data.get("below_minimum")
    if minimum and minimum.get("amount"):
        console.print(f"\nMinimum deposit {minimum['display']}. A smaller one is kept and credited once your deposits "
                      f"under the minimum add up to {minimum['display']}.", highlight=False)
        if waiting and waiting.get("amount"):
            console.print(f"Waiting now: {waiting['display']}.", highlight=False)
    console.print("\nCopy the address whole; check the first and last characters after pasting.")


@app.command("deposits")
def account_deposits(as_json: bool = typer.Option(False, "--json")) -> None:
    """Transfers that reached your deposit addresses, and whether they are credited."""
    data = api().get("/v1/account/deposits")
    if as_json:
        return emit_json(data)
    if data.get("crediting"):
        console.print(f"{data['crediting']} deposit(s) being credited: this takes a few minutes. Do not send again.")
    table = Table("block time", "asset", "amount", "status", "credited", "block")
    for d in data["deposits"]:
        if d.get("credited"):
            credited = d["credited"]["display"]
        elif d.get("status") == "below_minimum" and d.get("value"):
            credited = f"{d['value']['display']} waiting"
        else:
            credited = "-"
        table.add_row(local_time(d["block_time"]), _label(d), d["amount"], d["status_text"], credited,
                      str(d["block"]))
    console.print(table)


@app.command("fund")
def account_fund(
    gamma: Optional[str] = typer.Option(None, "--gamma", metavar="USD",
                                        help="Mint subnet 131 gamma with your TAO and send this many dollars of it."),
    tao_amount: Optional[str] = typer.Option(None, "--tao", metavar="TAO", help="Send this much TAO."),
    from_deposit: bool = typer.Option(False, "--from-deposit",
                                      help="With --gamma: send gamma already in your deposit at --hotkey, no mint."),
    wallet_name: str = typer.Option("default", "--wallet", help="Bittensor wallet name (its coldkey pays)."),
    hotkey: str = typer.Option("default", "--hotkey",
                               help="Hotkey of your gamma deposit (kept for gamma, not a staking hotkey)."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
    network: Optional[str] = typer.Option(None, "--network", help="Default: the network Unidroid runs on."),
    max_slippage: str = typer.Option("0.02", "--max-slippage",
                                     help="--gamma: how far below today's quote the mint may fall (0.02 = 2%)."),
    no_shield: bool = typer.Option(False, "--no-shield", help="--gamma: submit the mint without the MEV shield."),
    wait: int = typer.Option(300, "--wait", help="Seconds to wait for the credit (0: do not wait)."),
    forget_pending: bool = typer.Option(False, "--forget-pending",
                                        help="Clear an earlier payment whose outcome you have checked."),
    yes: bool = YES,
) -> None:
    """Add funds from your own Bittensor wallet, signed on this machine.

    --gamma USD mints gamma with TAO and sends exactly USD gamma (1 gamma = $1) in one transaction: if the
    transfer would fail, the mint is undone too. Any gamma minted beyond it stays in your own deposit at
    --hotkey; send it later with --gamma <USD> --from-deposit.
    """
    if forget_pending:
        n = funding.forget_pending()
        console.print(f"Cleared {n} payment(s) with an unknown outcome." if n else "No payment is pending.")
        return
    if (gamma is None) == (tao_amount is None):
        raise typer.BadParameter("Pass --gamma <USD> or --tao <TAO>.")
    if from_deposit and gamma is None:
        raise typer.BadParameter("--from-deposit goes with --gamma.")
    try:
        _fund(api(), gamma=gamma, tao_amount=tao_amount, from_deposit=from_deposit, wallet_name=wallet_name,
              hotkey_name=hotkey, wallet_path=wallet_path, network=network, max_slippage=max_slippage,
              shielded=not no_shield, wait=wait, yes=yes)
    except funding.FundingError as exc:
        raise wallet.WalletError(str(exc)) from None


def _fund(client: Api, *, gamma, tao_amount, from_deposit, wallet_name, hotkey_name, wallet_path, network,
          max_slippage, shielded, wait, yes, chain: funding.Chain | None = None) -> None:
    from decimal import Decimal, InvalidOperation

    info = client.get("/v1/account/deposit-info")
    want = "GAMMA" if gamma is not None else "TAO"
    asset = next((a for a in info["assets"] if a["asset"].startswith(want) and a["network"] == "bittensor"), None)
    if asset is None:
        raise funding.FundingError(f"Unidroid does not take {'gamma' if want == 'GAMMA' else 'TAO'} deposits now "
                                   "(see `udcli account deposit`).")
    if asset.get("mode") == "record":
        console.print("[yellow]Test mode: this deposit is recorded, not credited to your balance.[/yellow]")
    dest = asset["address"]
    net = network or client.get("/v1/platform").get("network") or "finney"
    w = funding.load_wallet(wallet_name, hotkey_name, wallet_path)
    coldkey, hot = funding.wallet_addresses(w)
    chain = chain or funding.SdkChain(net, coldkey)
    started = time.time()

    if tao_amount is not None:
        rao = funding.parse_tao(tao_amount)
        try:
            tao_usd = (client.get("/v1/platform/deposit-rates") or {}).get("TAO")
        except Exception:  # noqa: BLE001 - only for a warning
            tao_usd = None
        if tao_usd:
            _warn_below_minimum(info, Decimal(rao) / funding.RAO * Decimal(str(tao_usd)), yes)
        free = chain.free_rao(coldkey)
        if free <= rao:
            raise funding.FundingError(f"this wallet has {funding.fmt_tao(free)} free")
        console.print(f"Send [bold]{funding.fmt_tao(rao)}[/bold] from {coldkey}\n"
                      f"  to your Unidroid deposit address {dest}\n"
                      "  credited at the TAO/USD rate of the transfer's block.", highlight=False)
        confirm("Sign and send?", yes)
        funding.unlock(w)
        pid = funding.begin_payment("tao", dest, {"rao": rao, "network": net})
        sent = funding.submit(pid, lambda: chain.send_tao(w, dest, rao))
        _report(client, sent, "TAO", str(Decimal(rao) / funding.RAO), started, wait)
        return

    usd = funding.parse_usd(gamma)
    _warn_below_minimum(info, usd, yes)
    netuid = int(asset["netuid"])
    if from_deposit:
        units = funding.plan_from_deposit(chain, coldkey=coldkey, hotkey=hot, netuid=netuid, dest=dest, usd=usd)
        console.print(f"Send [bold]{funding.fmt_gamma(units)}[/bold] (${usd}) from your gamma deposit at {hot}\n"
                      f"  to your Unidroid deposit address {dest}", highlight=False)
        confirm("Sign and send?", yes)
        funding.unlock(w)
        pid = funding.begin_payment("gamma", dest, {"units": units, "network": net, "from_deposit": True})
        sent = funding.submit(pid, lambda: chain.send_gamma(w, netuid, hot, dest, units))
    else:
        try:
            slippage = Decimal(max_slippage)
        except InvalidOperation:
            raise funding.FundingError("--max-slippage is a fraction, e.g. 0.02") from None
        plan = funding.plan_gamma(chain, coldkey=coldkey, hotkey=hot, netuid=netuid, dest=dest, usd=usd,
                                  slippage=slippage)
        console.print(
            f"Mint gamma with [bold]{funding.fmt_tao(plan.rao)}[/bold] (quote: {funding.fmt_gamma(plan.quoted)}) into "
            f"your deposit at {hot},\n"
            f"  then send [bold]{funding.fmt_gamma(plan.units)}[/bold] = ${usd} to your Unidroid deposit address {dest}.\n"
            f"  One transaction: if the mint gives less than {funding.fmt_gamma(plan.min_out)}, nothing happens.\n"
            f"  About {funding.fmt_gamma(plan.leftover)} stays in your deposit (send it later with --from-deposit).\n"
            f"  Network fee: up to {funding.fmt_tao(plan.fee)}.", highlight=False)
        confirm("Sign and send?", yes)
        funding.unlock(w)
        pid = funding.begin_payment("gamma", dest, {"units": plan.units, "rao": plan.rao, "network": net})
        sent = funding.submit(pid, lambda: chain.mint_and_send(w, netuid, hot, plan.rao, plan.min_out, dest,
                                                               plan.units, shielded))
        units = plan.units
    _report(client, sent, asset["asset"], str(Decimal(units) / funding.GAMMA), started, wait)


def _warn_below_minimum(info: dict, usd, yes: bool) -> None:
    """Ask before sending a deposit that, with what already waits, stays under the minimum."""
    from decimal import Decimal

    minimum = Decimal((info.get("minimum") or {}).get("amount") or 0) / 1_000_000
    waiting = Decimal((info.get("below_minimum") or {}).get("amount") or 0) / 1_000_000
    if minimum <= 0 or usd + waiting >= minimum:
        return
    console.print(f"[yellow]About ${usd:.2f} is under the ${minimum:.2f} minimum deposit.[/yellow] It is kept, and "
                  f"credited once your deposits under the minimum add up to ${minimum:.2f}"
                  f" (waiting now: ${waiting:.2f}).", highlight=False)
    confirm("Send it anyway?", yes)


def _report(client: Api, sent: funding.Sent, asset: str, amount: str, started: float, wait: int) -> None:
    if not sent.ok:
        raise funding.FundingError(f"the chain refused it, nothing was sent: {sent.message}")
    console.print(f"[green]Sent[/green] in extrinsic {sent.extrinsic}.")
    if wait <= 0:
        console.print("It is credited about a minute after the block is final: `udcli account deposits`.")
        return
    console.print("Waiting for Unidroid to credit it (about a minute after the block is final)...")
    row = funding.wait_for_credit(lambda: client.get("/v1/account/deposits"), asset=asset, amount=amount,
                                  since=started, timeout_s=wait)
    if row is None:
        console.print("Not credited yet. It will be: check `udcli account deposits`. Do not send again.")
    elif row["status"] == "credited":
        bal = client.get("/v1/account/balance")
        console.print(f"[green]Credited {row['credited']['display']}[/green]. "
                      f"Balance: [bold]{money(bal.get('balance'))}[/bold]")
    elif row["status"] == "below_minimum":
        console.print(f"Received: {row['status_text']}. {row.get('note') or ''}".rstrip(), highlight=False)
    else:
        console.print(f"Received: {row['status_text']}.")


@app.command("ledger")
def account_ledger(as_json: bool = typer.Option(False, "--json")) -> None:
    """Deposits, fees, purchases, refunds and adjustments."""
    rows = api().get("/v1/account/ledger")
    if as_json:
        return emit_json(rows)
    table = Table("time", "kind", "amount", "balance after", "note")
    for r in rows:
        table.add_row(local_time(r["created_at"]), r["kind"], money(r.get("amount")),
                      money(r.get("balance_after")), r["note"])
    console.print(table)
