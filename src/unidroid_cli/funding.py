"""Funding the Unidroid balance from the user's own Bittensor wallet: TAO, or SN131 gamma minted and sent in one
atomic extrinsic. The keys never leave this machine; the server only gives out the user's deposit address.

``bittensor`` (the SDK) is imported lazily: ``pip install "unidroid-cli[fund]"``.

Gamma is minted one of two ways:

- **With TAO**: ``mint_gamma`` buys SN131 alpha with TAO and burns it.
- **With alpha**: ``mint_gamma_with_stake`` burns SN131 alpha the coldkey already has staked on a hotkey. The stake is
  destroyed, not unstaked. ``fund --gamma`` uses it when one stake position covers the amount (``--pay-with auto``),
  and TAO otherwise.

Safety rules:

- **Exact amount, atomic.** ``fund --gamma`` signs one ``Utility.batch_all``: the mint into the user's own deposit at
  their hotkey, then ``transfer_gamma`` of exactly the dollar amount from it to their Unidroid address. The mint's
  ``min_amount_out`` is the amount sent plus 0.1 gamma, so either the mint covers the transfer (and the remainder
  left in the deposit is a legal 0.1 gamma or more) or the whole extrinsic reverts: no TAO or alpha is spent on a
  mint that does not reach Unidroid.
- **One payment at a time.** Each payment is journaled before it is signed. While an earlier one's outcome is
  unknown (the process died, the connection dropped), no new one is built: check ``udcli account deposits`` and
  the wallet first, then ``udcli account fund --forget-pending``.
- **Only the server's address**, from ``/v1/account/deposit-info``, never one typed by the user.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from . import config

RAO = 10**9
GAMMA = 10**9            # chain units per gamma
MIN_GAMMA = GAMMA // 10  # 0.1 gamma: least a transfer takes and leaves
MAX_QUOTE_ROUNDS = 8


class FundingError(Exception):
    pass


class NoAlpha(FundingError):
    """The coldkey has no stake on the subnet to burn."""


# ---------------------------------------------------------------- amounts

def parse_usd(text: str) -> Decimal:
    """Dollars typed by a person: positive, at most cents."""
    try:
        value = Decimal(str(text).strip().removeprefix("$"))
    except InvalidOperation:
        raise FundingError(f"{text!r} is not a dollar amount") from None
    if not value.is_finite() or value <= 0:
        raise FundingError("the amount must be more than $0")
    if value != value.quantize(Decimal("0.01")):
        raise FundingError("the amount has more than 2 decimal places (cents)")
    return value


def parse_tao(text: str) -> int:
    """TAO typed by a person, in rao."""
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        raise FundingError(f"{text!r} is not a TAO amount") from None
    if not value.is_finite() or value <= 0:
        raise FundingError("the amount must be more than 0 TAO")
    rao = value * RAO
    if rao != rao.to_integral_value():
        raise FundingError("the amount has more than 9 decimal places")
    return int(rao)


def fmt_tao(rao: int) -> str:
    return f"{Decimal(rao) / RAO:.9f}".rstrip("0").rstrip(".") + " TAO"


def fmt_gamma(units: int) -> str:
    return f"{Decimal(units) / GAMMA:.9f}".rstrip("0").rstrip(".") + " gamma"


def fmt_alpha(rao: int) -> str:
    return f"{Decimal(rao) / RAO:.9f}".rstrip("0").rstrip(".") + " alpha"


# ---------------------------------------------------------------- chain

@dataclass(frozen=True)
class Sent:
    ok: bool
    extrinsic: str | None
    block: int | None
    message: str


class Chain(Protocol):
    def quote_mint(self, netuid: int, hotkey: str, rao: int) -> int:
        """Gamma units a mint of ``rao`` would credit now; raises FundingError with the chain's reason."""

    def deposit(self, netuid: int, hotkey: str) -> tuple[str | None, int]:
        """Owner coldkey and balance of the gamma deposit at ``hotkey`` (None, 0 when there is none)."""

    def free_rao(self, ss58: str) -> int: ...

    def mint_and_send_fee(self, coldkey: str, netuid: int, hotkey: str, rao: int, dest: str, units: int) -> int: ...

    def mint_and_send(self, wallet: Any, netuid: int, hotkey: str, rao: int, min_out: int, dest: str,
                      units: int, shielded: bool) -> Sent: ...

    def send_gamma(self, wallet: Any, netuid: int, hotkey: str, dest: str, units: int) -> Sent: ...

    def send_tao(self, wallet: Any, dest: str, rao: int) -> Sent: ...

    def stakes(self, coldkey: str, netuid: int) -> list[tuple[str, int]]:
        """(hotkey, alpha rao) of every stake ``coldkey`` holds on ``netuid``, empty ones left out."""

    def quote_mint_with_stake(self, netuid: int, stake_hotkey: str, hotkey: str, alpha: int) -> int:
        """Gamma units burning ``alpha`` of the stake on ``stake_hotkey`` would credit now; raises FundingError with
        the chain's reason."""

    def mint_with_stake_and_send_fee(self, coldkey: str, netuid: int, stake_hotkey: str, hotkey: str, alpha: int,
                                     dest: str, units: int) -> int: ...

    def mint_with_stake_and_send(self, wallet: Any, netuid: int, stake_hotkey: str, hotkey: str, alpha: int,
                                 min_out: int, dest: str, units: int, shielded: bool) -> Sent: ...


@dataclass(frozen=True)
class GammaPlan:
    usd: Decimal
    units: int        # gamma sent to Unidroid (= dollars credited)
    source: str       # "tao": bought alpha is burned; "alpha": staked alpha is burned
    amount: int       # TAO (rao) or alpha (its rao) the mint spends
    quoted: int       # gamma the mint would credit at the current quote
    min_out: int      # the mint reverts below this: units + 0.1 gamma
    fee: int          # estimated network fee, rao of TAO
    leftover: int     # gamma left in the user's deposit at the quote (at least 0.1)
    stake_hotkey: str | None = None  # "alpha": the hotkey the burned stake is on
    staked: int = 0                  # "alpha": the stake held there before the burn


def _check_gamma(chain: Chain, *, coldkey: str, hotkey: str, netuid: int, dest: str, usd: Decimal,
                 slippage: Decimal) -> tuple[int, int, int]:
    """(units sent, least gamma the mint may give, gamma already in the deposit), after the checks every mint
    shares."""
    if not Decimal("0.001") <= slippage <= Decimal("0.2"):
        raise FundingError("--max-slippage must be between 0.1% and 20%")
    units = int(usd * GAMMA)
    if units < MIN_GAMMA:
        raise FundingError("at least $0.10 (0.1 gamma) per transfer")
    if dest == coldkey:
        raise FundingError("the deposit address is this wallet's own coldkey")
    owner, held = chain.deposit(netuid, hotkey)
    if owner is not None and owner != coldkey:
        raise FundingError(f"the gamma deposit at hotkey {hotkey} belongs to another coldkey: pick another --hotkey")
    return units, units + MIN_GAMMA, held


def _size_mint(quote, min_out: int, slippage: Decimal, cap: int | None = None) -> tuple[int, int] | None:
    """(amount, gamma quoted) for the least amount whose quote, even ``slippage`` below it, still gives
    ``min_out``; None when no amount up to ``cap`` does."""
    target = int((Decimal(min_out) / (1 - slippage)).to_integral_value(ROUND_CEILING))
    # Probe the rate, then aim just past the target from either side: price impact makes the quote sublinear,
    # so a proportional step from below can fall short and is retried. Keep the least amount that covers it.
    amount, best = RAO // 10 if cap is None else min(RAO // 10, cap), None
    for _ in range(MAX_QUOTE_ROUNDS):
        quoted = quote(amount)
        if quoted <= 0:
            raise FundingError("the chain quotes no gamma for this mint")
        if quoted >= target:
            if best is None or amount < best[0]:
                best = (amount, quoted)
            if quoted <= target * Decimal("1.005"):
                break
        elif cap is not None and amount >= cap:
            break  # even all of it falls short
        amount = int((Decimal(amount) * target / quoted * Decimal("1.002")).to_integral_value(ROUND_CEILING))
        if cap is not None:
            amount = min(amount, cap)
    return best


def plan_gamma(chain: Chain, *, coldkey: str, hotkey: str, netuid: int, dest: str, usd: Decimal,
               slippage: Decimal) -> GammaPlan:
    """How much TAO to mint with so that, even ``slippage`` below today's quote, the mint covers the transfer of
    exactly ``usd`` gamma and leaves the 0.1 gamma the chain requires behind."""
    units, min_out, held = _check_gamma(chain, coldkey=coldkey, hotkey=hotkey, netuid=netuid, dest=dest, usd=usd,
                                        slippage=slippage)
    best = _size_mint(lambda rao: chain.quote_mint(netuid, hotkey, rao), min_out, slippage)
    if best is None:
        raise FundingError("could not find a mint amount that covers the transfer; try a smaller amount")
    rao, quoted = best
    fee = chain.mint_and_send_fee(coldkey, netuid, hotkey, rao, dest, units)
    free = chain.free_rao(coldkey)
    if free < rao + fee:
        raise FundingError(f"this wallet has {fmt_tao(free)} free; minting needs {fmt_tao(rao)} plus "
                           f"{fmt_tao(fee)} network fee")
    return GammaPlan(usd=usd, units=units, source="tao", amount=rao, quoted=quoted, min_out=min_out, fee=fee,
                     leftover=held + quoted - units)


def plan_gamma_from_stake(chain: Chain, *, coldkey: str, hotkey: str, netuid: int, dest: str, usd: Decimal,
                          slippage: Decimal, stake_hotkey: str | None = None) -> GammaPlan:
    """As ``plan_gamma``, burning alpha the coldkey has staked on ``netuid`` instead of buying it with TAO.

    The burn comes from one stake position: ``stake_hotkey`` when given, else the largest. Raises ``NoAlpha`` when
    there is no stake to burn."""
    units, min_out, held = _check_gamma(chain, coldkey=coldkey, hotkey=hotkey, netuid=netuid, dest=dest, usd=usd,
                                        slippage=slippage)
    positions = sorted(((h, a) for h, a in chain.stakes(coldkey, netuid) if a > 0), key=lambda p: -p[1])
    if not positions:
        raise NoAlpha(f"this wallet has no subnet {netuid} stake")
    if stake_hotkey is not None:
        named = [p for p in positions if p[0] == stake_hotkey]
        if not named:
            raise NoAlpha(f"this wallet has no subnet {netuid} stake on {stake_hotkey}")
        positions = named
    stake_hot, staked = positions[0]
    best = _size_mint(lambda alpha: chain.quote_mint_with_stake(netuid, stake_hot, hotkey, alpha), min_out,
                      slippage, cap=staked)
    if best is None:
        raise FundingError(f"{fmt_alpha(staked)} staked on {stake_hot} does not cover ${usd} with "
                           f"{slippage:%} slippage")
    alpha, quoted = best
    fee = chain.mint_with_stake_and_send_fee(coldkey, netuid, stake_hot, hotkey, alpha, dest, units)
    free = chain.free_rao(coldkey)
    if free < fee:
        raise FundingError(f"this wallet has {fmt_tao(free)} free; the network fee needs {fmt_tao(fee)}")
    return GammaPlan(usd=usd, units=units, source="alpha", amount=alpha, quoted=quoted, min_out=min_out, fee=fee,
                     leftover=held + quoted - units, stake_hotkey=stake_hot, staked=staked)


def plan_from_deposit(chain: Chain, *, coldkey: str, hotkey: str, netuid: int, dest: str, usd: Decimal) -> int:
    """Gamma units to send from gamma already in the user's deposit (a remainder of an earlier mint)."""
    units = int(usd * GAMMA)
    if units < MIN_GAMMA:
        raise FundingError("at least $0.10 (0.1 gamma) per transfer")
    if dest == coldkey:
        raise FundingError("the deposit address is this wallet's own coldkey")
    owner, held = chain.deposit(netuid, hotkey)
    if owner is None:
        raise FundingError(f"there is no gamma deposit at hotkey {hotkey}")
    if owner != coldkey:
        raise FundingError(f"the gamma deposit at hotkey {hotkey} belongs to another coldkey")
    rest = held - units
    if rest < 0:
        raise FundingError(f"the deposit holds {fmt_gamma(held)}")
    if 0 < rest < MIN_GAMMA:
        raise FundingError(f"the deposit holds {fmt_gamma(held)}: send all of it, or leave at least 0.1 gamma")
    return units


# ---------------------------------------------------------------- one payment at a time

def journal_path() -> Path:
    return config.home() / "payments.jsonl"


def _journal() -> list[dict]:
    path = journal_path()
    if not path.exists():
        return []
    rows: dict[str, dict] = {}
    for line in path.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["id"]] = {**rows.get(row["id"], {}), **row}
    return list(rows.values())


def _append(row: dict) -> None:
    path = journal_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def unknown_payments() -> list[dict]:
    return [r for r in _journal() if r.get("state") == "signing"]


def begin_payment(kind: str, dest: str, detail: dict) -> str:
    if pending := unknown_payments():
        p = pending[0]
        raise FundingError(
            f"an earlier payment's outcome is unknown ({p['kind']} to {p['dest']}, started {p['started_at']}). "
            "Check `udcli account deposits` and your wallet; once you know what happened, run "
            "`udcli account fund --forget-pending`.")
    pid = uuid.uuid4().hex
    _append({"id": pid, "kind": kind, "dest": dest, "state": "signing", **detail,
             "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return pid


def end_payment(pid: str, sent: Sent) -> None:
    _append({"id": pid, "state": "sent" if sent.ok else "failed", "extrinsic": sent.extrinsic,
             "block": sent.block, "message": sent.message})


def unlock(wallet):
    """Ask for the coldkey password now, before the payment is journaled: a wrong password or a cancelled prompt
    then leaves nothing pending. Returns what to pay with: the SDK's signer for the wallet, already unlocked. Handing
    the SDK the wallet itself would make it build its own signer, which decrypts the keyfile, and asks, again."""
    if not hasattr(wallet, "unlock_coldkey"):
        return wallet
    from bittensor.signing import resolve_signer

    try:
        signer = resolve_signer(wallet, "coldkey")
        if hasattr(signer, "_unlock"):  # WalletSigner, PqMigrationSigner: decrypt once, keep the key
            signer._unlock()
        else:
            wallet.unlock_coldkey()
            signer = wallet
    except (KeyboardInterrupt, EOFError):
        raise
    except Exception as exc:
        raise FundingError(f"could not unlock the coldkey: {exc}") from exc
    return signer


def submit(pid: str, send) -> Sent:
    """Run ``send`` and journal its outcome. An error during it may come after the extrinsic was broadcast, so the
    payment stays pending (unknown) until the user has checked."""
    try:
        sent = send()
    except FundingError:
        raise
    except Exception as exc:
        raise FundingError(
            f"the outcome is unknown ({type(exc).__name__}: {exc}). Do not pay again yet: check `udcli account "
            "deposits` and your wallet, then `udcli account fund --forget-pending`.") from exc
    end_payment(pid, sent)
    return sent


def forget_pending() -> int:
    pending = unknown_payments()
    for p in pending:
        _append({"id": p["id"], "state": "forgotten"})
    return len(pending)


# ---------------------------------------------------------------- the live network

def _sdk():
    try:
        import bittensor
        from bittensor._generated import calls
        from bittensor.sync import SyncClient
    except ImportError as exc:
        raise FundingError('the bittensor SDK is not installed: pip install "unidroid-cli[fund]"') from exc
    return bittensor, calls, SyncClient


def load_wallet(name: str, hotkey: str, path: str | None):
    bittensor, _, _ = _sdk()
    wallet = bittensor.Wallet(name, hotkey, path) if path else bittensor.Wallet(name, hotkey)
    if not wallet.coldkeypub_file.exists_on_device():
        raise FundingError(f"wallet '{name}' not found. Pass --wallet (check `btcli wallet list`).")
    if not wallet.hotkeypub_file.exists_on_device() and not wallet.hotkey_file.exists_on_device():
        raise FundingError(f"hotkey '{hotkey}' not found in wallet '{name}'. Pass --hotkey, or create one for gamma: "
                           f"`btcli wallet new_hotkey --wallet.name {name} --wallet.hotkey gamma`.")
    return wallet


def wallet_addresses(wallet) -> tuple[str, str]:
    """(coldkey, hotkey) SS58 addresses, read from the public key files: nothing is unlocked."""
    hot = wallet.hotkeypub if wallet.hotkeypub_file.exists_on_device() else wallet.hotkey
    return wallet.coldkeypub.ss58_address, hot.ss58_address


class _PublicWallet:
    """Enough of a wallet for plans and previews, which never sign."""

    def __init__(self, coldkey: str):
        self.coldkeypub = self.coldkey = self.hotkey = _PublicKey(coldkey)


@dataclass
class _PublicKey:
    ss58_address: str
    crypto_type: int = 1


class SdkChain:
    """The network through the SDK. ``coldkey`` is the payer's address: plans and previews run as it, unsigned."""

    def __init__(self, network: str, coldkey: str):
        self.bittensor, self.calls, client = _sdk()
        self.client = client(network)
        self._viewer = _PublicWallet(coldkey)

    def quote_mint(self, netuid, hotkey, rao):
        b = self.bittensor
        try:
            plan = self.client.plan(b.MintGamma(netuid, hotkey, b.rao(rao)), self._viewer)
        except Exception as exc:  # the chain's reason, e.g. the subnet does not mint gamma
            raise FundingError(f"the chain refuses this mint: {exc}") from exc
        if getattr(plan, "violations", None):
            raise FundingError("the chain refuses this mint: " + "; ".join(map(str, plan.violations)))
        return int(Decimal(plan.preview["gamma"]) * GAMMA)

    def deposit(self, netuid, hotkey):
        row = self.client.query(("SubtensorModule", "GammaDeposits"), [netuid, hotkey])
        if not row:
            return None, 0
        return str(row["coldkey"]), int(row["balance"])

    def free_rao(self, ss58):
        data = (self.client.query(("System", "Account"), [ss58]) or {}).get("data") or {}
        return max(0, int(data.get("free", 0)) - int(data.get("frozen", 0)))

    def _batch(self, netuid, hotkey, rao, min_out, dest, units):
        c, compose = self.calls, self.client.compose
        return c.Utility.batch_all(calls=[
            compose(c.SubtensorModule.mint_gamma(hotkey=hotkey, netuid=netuid, amount=rao, min_amount_out=min_out,
                                                 daily_spend_cap=None)),
            compose(c.SubtensorModule.transfer_gamma(destination_coldkey=dest, origin_hotkey=hotkey,
                                                     destination_hotkey=None, netuid=netuid, amount=units)),
        ])

    def mint_and_send_fee(self, coldkey, netuid, hotkey, rao, dest, units):
        # The SDK's batch preview checks the transfer against the deposit as it is before the mint, so it only
        # serves for the fee here; plan_gamma checks what the transfer needs.
        b = self.bittensor
        batch = b.Batch([b.MintGamma(netuid, hotkey, b.rao(rao)),
                         b.TransferGamma(netuid, dest, str(Decimal(units) / GAMMA), origin_hotkey_ss58=hotkey)])
        pf = self.client.preflight(batch, self._viewer, shielded=False)
        fee = pf.estimated_fee.rao if pf.estimated_fee is not None else RAO // 1000
        return int(fee * 2)  # MEV shield carrier and headroom

    def mint_and_send(self, wallet, netuid, hotkey, rao, min_out, dest, units, shielded):
        call = self._batch(netuid, hotkey, rao, min_out, dest, units)
        return self._sent(self.client.submit_call(call, wallet, shielded=shielded))

    def send_gamma(self, wallet, netuid, hotkey, dest, units):
        b = self.bittensor
        intent = b.TransferGamma(netuid, dest, str(Decimal(units) / GAMMA), origin_hotkey_ss58=hotkey)
        return self._sent(self.client.execute(intent, wallet, shielded=False))

    def send_tao(self, wallet, dest, rao):
        b = self.bittensor
        return self._sent(self.client.execute(b.Transfer(dest, amount_tao=b.rao(rao), keep_alive=True), wallet,
                                              shielded=False))

    def stakes(self, coldkey, netuid):
        from bittensor._generated.runtime_apis import StakeInfoRuntimeApi

        rows = self.client.runtime(StakeInfoRuntimeApi.get_stake_info_for_coldkey, [coldkey]) or []
        return [(str(r["hotkey"]), int(r["stake"])) for r in rows
                if int(r["netuid"]) == netuid and int(r["stake"]) > 0]

    def quote_mint_with_stake(self, netuid, stake_hotkey, hotkey, alpha):
        b = self.bittensor
        intent = b.MintGammaWithStake(netuid, hotkey, b.rao(alpha, netuid), origin_hotkey_ss58=stake_hotkey)
        try:
            plan = self.client.plan(intent, self._viewer)
        except Exception as exc:  # the chain's reason, e.g. the stake is locked
            raise FundingError(f"the chain refuses this burn: {exc}") from exc
        if getattr(plan, "violations", None):
            raise FundingError("the chain refuses this burn: " + "; ".join(map(str, plan.violations)))
        return int(Decimal(plan.preview["gamma"]) * GAMMA)

    def _stake_batch(self, netuid, stake_hotkey, hotkey, alpha, min_out, dest, units):
        c, compose = self.calls, self.client.compose
        return c.Utility.batch_all(calls=[
            compose(c.SubtensorModule.mint_gamma_with_stake(origin_hotkey=stake_hotkey, destination_hotkey=hotkey,
                                                            netuid=netuid, alpha_amount=alpha,
                                                            min_amount_out=min_out, daily_spend_cap=None)),
            compose(c.SubtensorModule.transfer_gamma(destination_coldkey=dest, origin_hotkey=hotkey,
                                                     destination_hotkey=None, netuid=netuid, amount=units)),
        ])

    def mint_with_stake_and_send_fee(self, coldkey, netuid, stake_hotkey, hotkey, alpha, dest, units):
        # As for mint_and_send_fee: the preview serves only for the fee.
        b = self.bittensor
        batch = b.Batch([b.MintGammaWithStake(netuid, hotkey, b.rao(alpha, netuid), origin_hotkey_ss58=stake_hotkey),
                         b.TransferGamma(netuid, dest, str(Decimal(units) / GAMMA), origin_hotkey_ss58=hotkey)])
        pf = self.client.preflight(batch, self._viewer, shielded=False)
        fee = pf.estimated_fee.rao if pf.estimated_fee is not None else RAO // 1000
        return int(fee * 2)  # MEV shield carrier and headroom

    def mint_with_stake_and_send(self, wallet, netuid, stake_hotkey, hotkey, alpha, min_out, dest, units, shielded):
        call = self._stake_batch(netuid, stake_hotkey, hotkey, alpha, min_out, dest, units)
        return self._sent(self.client.submit_call(call, wallet, shielded=shielded))

    @staticmethod
    def _sent(result) -> Sent:
        ext = getattr(result, "extrinsic_id", None)
        block = None
        if isinstance(ext, str) and "-" in ext:
            try:
                block = int(ext.split("-")[0])
            except ValueError:
                block = None
        error = getattr(result, "error", None)
        return Sent(ok=bool(getattr(result, "success", False)), extrinsic=ext, block=block,
                    message=str(error or getattr(result, "message", "") or ""))


def wait_for_credit(get_deposits, *, asset: str, amount: str, since: float, timeout_s: int,
                    sleep=time.sleep, now=time.time) -> dict | None:
    """The deposit row for this payment once the server credits it (None at the timeout)."""
    deadline = now() + timeout_s
    while True:
        for d in get_deposits().get("deposits", []):
            created = datetime.fromisoformat(d["created_at"].replace("Z", "+00:00")).timestamp()
            if (d["asset"] == asset and Decimal(d["amount"]) == Decimal(amount) and created >= since - 60
                    and d["status"] in ("credited", "below_minimum", "unattributed", "held", "recorded")):
                return d
        if now() >= deadline:
            return None
        sleep(10)


# ---------------------------------------------------------------- the gamma service: linking a hotkey

GAMMA_HOTKEYS = "/v1/account/gamma-hotkeys"


def load_hotkey_signer(name: str, hotkey: str, path: str | None):
    """The SDK signer for the wallet's hotkey (a hotkey file is normally not encrypted)."""
    bittensor, _, _ = _sdk()
    from bittensor.signing import resolve_signer

    wallet = bittensor.Wallet(name, hotkey, path) if path else bittensor.Wallet(name, hotkey)
    if not wallet.hotkey_file.exists_on_device():
        raise FundingError(f"hotkey '{hotkey}' not found in wallet '{name}' (its private key is needed to sign). "
                           "Pass --wallet and --hotkey (check `btcli wallet list`).")
    try:
        return resolve_signer(wallet, "hotkey")
    except Exception as exc:
        raise FundingError(f"could not load the hotkey: {exc}") from exc


def link_hotkey(client: Any, signer: Any, sign: Any = None) -> dict:
    """Link the signer's hotkey to the logged-in account: a POST sent with the account's API key and signed by the
    hotkey with btauth/1 for the service hotkey. The signed body names the account, so the request links no other.
    ``sign`` is ``bittensor.http_auth.sign`` (injectable for tests)."""
    from urllib.parse import urlsplit

    info = client.get(GAMMA_HOTKEYS)
    service = info.get("service_hotkey")
    if not service:
        raise FundingError("the Unidroid gamma service is not open yet")
    if sign is None:
        _sdk()
        from bittensor.http_auth import sign
    profile = client.get("/v1/account/profile")
    body = json.dumps({"user_id": profile["id"]}).encode()
    target = urlsplit(client.base).path.rstrip("/") + GAMMA_HOTKEYS
    headers = sign(signer, method="POST", path=target, body=body, receiver_ss58=service)
    out = client.request("POST", GAMMA_HOTKEYS, content=body, headers={**headers, "Content-Type": "application/json"})
    return {**out, "service_hotkey": service, "netuid": info.get("netuid")}
