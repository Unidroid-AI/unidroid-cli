"""udcli account: the balance, adding funds (TAO, SN131 gamma, USDC on Base) and the ledger."""

from __future__ import annotations

import time
from typing import Optional

import typer

from .. import funding, wallet
from .._common import YES, Table, api, confirm, console, emit_json, group, local_time, money
from ..http import Api

app = group("Balance, adding funds (TAO, SN131 gamma from alpha or TAO, USDC) and the ledger.")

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


FUND_HELP = (
    "Add funds from your own Bittensor wallet (TAO, or SN131 gamma minted from alpha or TAO), signed here."
    "\n\n"
    "--gamma USD mints SN131 gamma and sends exactly USD gamma (1 gamma = $1) to your Unidroid address in one "
    "transaction: if the transfer would fail, the mint is undone too. Any gamma minted beyond it stays in your own "
    "deposit at --hotkey; send it later with --gamma USD --from-deposit."
    "\n\n"
    "The gamma is minted one of two ways (--pay-with). alpha: burns SN131 alpha your coldkey has staked, from "
    "--stake-hotkey or else your largest stake position; the stake is destroyed, not unstaked. tao: buys the alpha "
    "with TAO and burns it. auto, the default: alpha when that stake position covers the amount, else TAO. The "
    "preview says which, and nothing is signed before you confirm. The network fee is paid in TAO either way."
    "\n\n"
    "Examples:"
    "\n\n"
    "udcli account fund --gamma 25 --wallet miner --hotkey gamma"
    "\n\n"
    "udcli account fund --gamma 25 --pay-with tao --wallet miner --hotkey gamma"
    "\n\n"
    "udcli account fund --gamma 25 --pay-with alpha --stake-hotkey 5F... --wallet miner --hotkey gamma"
    "\n\n"
    "udcli account fund --tao 0.5 --wallet miner"
)


@app.command("fund", help=FUND_HELP,
             short_help="Add funds from your Bittensor wallet: TAO, or gamma minted from SN131 alpha or TAO.")
def account_fund(
    gamma: Optional[str] = typer.Option(None, "--gamma", metavar="USD",
                                        help="Mint subnet 131 gamma (from your alpha stake or TAO, see --pay-with) and send this many dollars of it."),
    tao_amount: Optional[str] = typer.Option(None, "--tao", metavar="TAO", help="Send this much TAO."),
    pay_with: str = typer.Option("auto", "--pay-with", metavar="auto|alpha|tao",
                                 help="--gamma: burn your subnet 131 alpha stake, or mint with TAO. auto: alpha when "
                                      "one stake position covers the amount, else TAO."),
    stake_hotkey: Optional[str] = typer.Option(None, "--stake-hotkey", metavar="SS58",
                                               help="--gamma with alpha: the hotkey whose stake is burned "
                                                    "(default: the largest position)."),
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
    if forget_pending:
        n = funding.forget_pending()
        console.print(f"Cleared {n} payment(s) with an unknown outcome." if n else "No payment is pending.")
        return
    if (gamma is None) == (tao_amount is None):
        raise typer.BadParameter("Pass --gamma <USD> or --tao <TAO>.")
    if from_deposit and gamma is None:
        raise typer.BadParameter("--from-deposit goes with --gamma.")
    if pay_with not in ("auto", "alpha", "tao"):
        raise typer.BadParameter("--pay-with is auto, alpha or tao.")
    if (pay_with != "auto" or stake_hotkey) and (gamma is None or from_deposit):
        raise typer.BadParameter("--pay-with and --stake-hotkey go with --gamma, when it mints.")
    if stake_hotkey and pay_with == "tao":
        raise typer.BadParameter("--stake-hotkey burns alpha: it does not go with --pay-with tao.")
    try:
        _fund(api(), gamma=gamma, tao_amount=tao_amount, from_deposit=from_deposit, wallet_name=wallet_name,
              hotkey_name=hotkey, wallet_path=wallet_path, network=network, max_slippage=max_slippage,
              shielded=not no_shield, wait=wait, yes=yes, pay_with=pay_with, stake_hotkey=stake_hotkey)
    except funding.FundingError as exc:
        raise wallet.WalletError(str(exc)) from None


def _fund(client: Api, *, gamma, tao_amount, from_deposit, wallet_name, hotkey_name, wallet_path, network,
          max_slippage, shielded, wait, yes, pay_with="auto", stake_hotkey=None,
          chain: funding.Chain | None = None) -> None:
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
        signer = funding.unlock(w)
        pid = funding.begin_payment("tao", dest, {"rao": rao, "network": net})
        sent = funding.submit(pid, lambda: chain.send_tao(signer, dest, rao))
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
        signer = funding.unlock(w)
        pid = funding.begin_payment("gamma", dest, {"units": units, "network": net, "from_deposit": True})
        sent = funding.submit(pid, lambda: chain.send_gamma(signer, netuid, hot, dest, units))
    else:
        try:
            slippage = Decimal(max_slippage)
        except InvalidOperation:
            raise funding.FundingError("--max-slippage is a fraction, e.g. 0.02") from None
        args = {"coldkey": coldkey, "hotkey": hot, "netuid": netuid, "dest": dest, "usd": usd, "slippage": slippage}
        plan = None
        if pay_with in ("auto", "alpha"):
            try:
                plan = funding.plan_gamma_from_stake(chain, stake_hotkey=stake_hotkey, **args)
            except funding.FundingError as exc:
                if pay_with == "alpha":
                    raise
                if not isinstance(exc, funding.NoAlpha):
                    console.print(f"[yellow]Not burning alpha: {exc}.[/yellow] Minting with TAO instead.",
                                  highlight=False)
        if plan is None:
            plan = funding.plan_gamma(chain, **args)
        if plan.source == "alpha":
            console.print(
                f"Burn [bold]{funding.fmt_alpha(plan.amount)}[/bold] of your subnet {netuid} stake on "
                f"{plan.stake_hotkey} (it holds {funding.fmt_alpha(plan.staked)}; quote: "
                f"{funding.fmt_gamma(plan.quoted)}) into your gamma deposit at {hot},\n"
                f"  then send [bold]{funding.fmt_gamma(plan.units)}[/bold] = ${usd} to your Unidroid deposit address "
                f"{dest}.\n"
                "  The burned stake is destroyed, not unstaked. To mint with TAO instead: --pay-with tao.\n"
                f"  One transaction: if the burn gives less than {funding.fmt_gamma(plan.min_out)}, nothing happens.\n"
                f"  About {funding.fmt_gamma(plan.leftover)} stays in your deposit (send it later with --from-deposit).\n"
                f"  Network fee: up to {funding.fmt_tao(plan.fee)}.", highlight=False)
        else:
            console.print(
                f"Mint gamma with [bold]{funding.fmt_tao(plan.amount)}[/bold] (quote: {funding.fmt_gamma(plan.quoted)}) "
                f"into your deposit at {hot},\n"
                f"  then send [bold]{funding.fmt_gamma(plan.units)}[/bold] = ${usd} to your Unidroid deposit address "
                f"{dest}.\n"
                f"  One transaction: if the mint gives less than {funding.fmt_gamma(plan.min_out)}, nothing happens.\n"
                f"  About {funding.fmt_gamma(plan.leftover)} stays in your deposit (send it later with --from-deposit).\n"
                f"  Network fee: up to {funding.fmt_tao(plan.fee)}.", highlight=False)
        confirm("Sign and send?", yes)
        signer = funding.unlock(w)
        if plan.source == "alpha":
            pid = funding.begin_payment("gamma", dest, {"units": plan.units, "alpha": plan.amount,
                                                        "stake_hotkey": plan.stake_hotkey, "network": net})
            sent = funding.submit(pid, lambda: chain.mint_with_stake_and_send(
                signer, netuid, plan.stake_hotkey, hot, plan.amount, plan.min_out, dest, plan.units, shielded))
        else:
            pid = funding.begin_payment("gamma", dest, {"units": plan.units, "rao": plan.amount, "network": net})
            sent = funding.submit(pid, lambda: chain.mint_and_send(signer, netuid, hot, plan.amount, plan.min_out, dest,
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


LINK_HELP = (
    "Link a hotkey to your Unidroid account, so gamma it spends at the Unidroid service is credited to your balance "
    "($1 per gamma). The hotkey signs the request here; nothing is sent on chain. Spends it made before linking are "
    "credited too."
    "\n\n"
    "Then spend from that hotkey's subnet 131 gamma deposit:"
    "\n\n"
    "btcli gamma spend --netuid 131 --service-hotkey <service hotkey> --amount <gamma> --wallet.name W --wallet.hotkey H"
    "\n\n"
    "udcli account hotkeys shows the service hotkey."
)


@app.command("link-hotkey", help=LINK_HELP, short_help="Link a hotkey whose gamma spends credit your balance.")
def account_link_hotkey(
    wallet_name: str = typer.Option("default", "--wallet", help="Bittensor wallet name."),
    hotkey: str = typer.Option("default", "--hotkey", help="Hotkey to link: the one whose gamma deposit spends."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    try:
        signer = funding.load_hotkey_signer(wallet_name, hotkey, wallet_path)
        out = funding.link_hotkey(api(), signer)
    except funding.FundingError as exc:
        raise wallet.WalletError(str(exc)) from None
    if as_json:
        return emit_json(out)
    console.print(f"Linked hotkey {out['hotkey']}.", highlight=False)
    if out.get("credited_spends"):
        console.print(f"{out['credited_spends']} earlier spend(s) from it are being credited.")
    console.print(f"Spend gamma from its subnet {out.get('netuid') or 131} deposit at the service hotkey "
                  f"{out['service_hotkey']}:", highlight=False)
    console.print(f"  btcli gamma spend --netuid {out.get('netuid') or 131} --service-hotkey {out['service_hotkey']} "
                  f"--amount <gamma> --wallet.name {wallet_name} --wallet.hotkey {hotkey}", markup=False,
                  highlight=False, soft_wrap=True)


@app.command("hotkeys")
def account_hotkeys(as_json: bool = typer.Option(False, "--json")) -> None:
    """Hotkeys whose gamma spends at the Unidroid service credit your balance, and the service hotkey."""
    data = api().get(funding.GAMMA_HOTKEYS)
    if as_json:
        return emit_json(data)
    if not data.get("service_hotkey"):
        console.print("The Unidroid gamma service is not open yet.")
        return
    console.print(f"Service hotkey (subnet {data['netuid']}): {data['service_hotkey']}", highlight=False)
    if not data["hotkeys"]:
        console.print("No hotkey linked. Link one: udcli account link-hotkey --wallet W --hotkey H")
        return
    table = Table("hotkey", "linked")
    for h in data["hotkeys"]:
        table.add_row(h["hotkey"], local_time(h["linked_at"]))
    console.print(table)


@app.command("unlink-hotkey")
def account_unlink_hotkey(hotkey: str = typer.Argument(..., help="SS58 address of the linked hotkey."),
                          yes: bool = YES) -> None:
    """Stop crediting your balance with this hotkey's future gamma spends."""
    confirm(f"Unlink {hotkey}? Gamma it spends from now on is not credited until an account links it.", yes)
    api().delete(f"{funding.GAMMA_HOTKEYS}/{hotkey}")
    console.print(f"Unlinked {hotkey}.", highlight=False)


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
