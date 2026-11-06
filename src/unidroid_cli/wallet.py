"""Bittensor wallet signing. ``bittensor-wallet`` is imported lazily (``pip install "unidroid-cli[wallet]"``)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


class WalletError(Exception):
    pass


@dataclass
class Signer:
    ss58: str
    sign: Callable[[bytes], str]  # returns hex signature


def _wallet(name: str, hotkey: str, path: str | None):
    try:
        from bittensor_wallet import Wallet
    except ImportError as exc:
        raise WalletError(
            "bittensor-wallet is not installed. Install it with `pip install bittensor-wallet` "
            "or `pip install \"unidroid-cli[wallet]\"`."
        ) from exc
    kwargs = {"name": name, "hotkey": hotkey}
    if path:
        kwargs["path"] = path
    return Wallet(**kwargs)


def hotkey_signer(name: str, hotkey: str, path: str | None = None) -> Signer:
    wallet = _wallet(name, hotkey, path)
    if not wallet.hotkey_file.exists_on_device():
        raise WalletError(
            f"hotkey '{hotkey}' not found for wallet '{name}'. "
            f"Pass --wallet and --hotkey (check `btcli wallet list`)."
        )
    kp = wallet.hotkey
    return Signer(kp.ss58_address, lambda msg: kp.sign(msg).hex())


def coldkey_signer(name: str, path: str | None = None) -> Signer:
    wallet = _wallet(name, "default", path)
    if not wallet.coldkey_file.exists_on_device():
        raise WalletError(
            f"coldkey for wallet '{name}' not found. Pass --wallet (check `btcli wallet list`)."
        )
    kp = wallet.coldkey  # prompts for the coldkey password
    return Signer(kp.ss58_address, lambda msg: kp.sign(msg).hex())


def coldkey_address(name: str, path: str | None = None) -> str:
    """Public SS58 of a wallet coldkey. Does not unlock the key."""
    wallet = _wallet(name, "default", path)
    pub = wallet.coldkeypub_file
    if not pub.exists_on_device():
        raise WalletError(
            f"coldkey for wallet '{name}' not found. Pass --wallet (check `btcli wallet list`)."
        )
    return wallet.coldkeypub.ss58_address
