"""udcli account fund: the gamma mint is sized so the transfer always fits, one payment at a time, and the
end-to-end path against the real backend with a fake chain (no keys, no network)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from unidroid_cli import funding
from unidroid_cli.funding import GAMMA, MIN_GAMMA, RAO, FundingError, Sent

COLD, HOT, DEST, OTHER = "5Cold", "5Hot", "5Dest", "5Other"


class FakeChain:
    """1 TAO mints ``rate`` gamma, less a price impact that grows with the size of the mint."""

    def __init__(self, rate: int = 160, free: int = 10 * RAO, deposit=(None, 0), impact: float = 0.01):
        self.rate, self.free, self.dep, self.impact = rate, free, deposit, impact
        self.sent: list[tuple] = []
        self.result = Sent(ok=True, extrinsic="100-2", block=100, message="")

    def quote_mint(self, netuid, hotkey, rao):
        tao = rao / RAO
        return int(tao * self.rate * (1 - self.impact * tao) * GAMMA)

    def deposit(self, netuid, hotkey):
        return self.dep

    def free_rao(self, ss58):
        return self.free

    def mint_and_send_fee(self, coldkey, netuid, hotkey, rao, dest, units):
        return RAO // 1000

    def mint_and_send(self, wallet, netuid, hotkey, rao, min_out, dest, units, shielded):
        self.sent.append(("mint_and_send", rao, min_out, dest, units, shielded))
        return self.result

    def send_gamma(self, wallet, netuid, hotkey, dest, units):
        self.sent.append(("send_gamma", dest, units))
        return self.result

    def send_tao(self, wallet, dest, rao):
        self.sent.append(("send_tao", dest, rao))
        return self.result


def plan(chain, usd="25", slippage="0.02", **kw):
    args = {"coldkey": COLD, "hotkey": HOT, "netuid": 131, "dest": DEST, "usd": Decimal(usd),
            "slippage": Decimal(slippage), **kw}
    return funding.plan_gamma(chain, **args)


@pytest.mark.parametrize("usd", ["0.1", "1", "25", "199.99", "1000"])
@pytest.mark.parametrize("slippage", ["0.005", "0.02", "0.1"])
def test_the_mint_covers_the_transfer_even_at_full_slippage(usd, slippage):
    chain = FakeChain()
    p = plan(chain, usd, slippage)
    assert p.units == int(Decimal(usd) * GAMMA)
    assert p.min_out == p.units + MIN_GAMMA  # the chain reverts the batch below this
    # At the worst price the user accepted, the mint still covers the transfer and leaves 0.1 gamma behind.
    assert p.quoted * (1 - Decimal(slippage)) >= p.min_out
    assert p.leftover >= MIN_GAMMA
    # And it does not overspend: within a few tenths of a percent of the least TAO that would do.
    assert p.quoted * (1 - Decimal(slippage)) <= p.min_out * Decimal("1.01")


def test_refusals():
    with pytest.raises(FundingError, match="0.10"):
        plan(FakeChain(), "0.09")
    with pytest.raises(FundingError, match="own coldkey"):
        plan(FakeChain(), dest=COLD)
    with pytest.raises(FundingError, match="another coldkey"):
        plan(FakeChain(deposit=(OTHER, 5 * GAMMA)))
    with pytest.raises(FundingError, match="free"):
        plan(FakeChain(free=RAO // 100))
    with pytest.raises(FundingError, match="slippage"):
        plan(FakeChain(), slippage="0.5")
    with pytest.raises(FundingError, match="cents"):
        funding.parse_usd("1.005")
    with pytest.raises(FundingError, match="more than"):
        funding.parse_usd("0")
    assert funding.parse_usd("$12.50") == Decimal("12.50")
    assert funding.parse_tao("0.000000001") == 1
    with pytest.raises(FundingError):
        funding.parse_tao("0.0000000001")


def test_an_existing_deposit_of_ones_own_is_used():
    p = plan(FakeChain(deposit=(COLD, 3 * GAMMA)))
    assert p.leftover >= 3 * GAMMA + MIN_GAMMA


def test_sending_from_the_deposit_follows_the_chain_rules():
    def send(usd, held, owner=COLD):
        return funding.plan_from_deposit(FakeChain(deposit=(owner, held)), coldkey=COLD, hotkey=HOT, netuid=131,
                                         dest=DEST, usd=Decimal(usd))

    assert send("5", 5 * GAMMA) == 5 * GAMMA  # all of it
    assert send("5", 5 * GAMMA + MIN_GAMMA) == 5 * GAMMA  # leaving exactly 0.1
    with pytest.raises(FundingError, match="leave at least 0.1"):
        send("5", 5 * GAMMA + MIN_GAMMA - 1)
    with pytest.raises(FundingError, match="holds"):
        send("6", 5 * GAMMA)
    with pytest.raises(FundingError, match="no gamma deposit"):
        send("1", 0, owner=None)
    with pytest.raises(FundingError, match="another coldkey"):
        send("1", 5 * GAMMA, owner=OTHER)


def test_one_payment_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    pid = funding.begin_payment("gamma", DEST, {"units": 1})
    with pytest.raises(FundingError, match="outcome is unknown"):
        funding.begin_payment("tao", DEST, {"rao": 1})
    funding.end_payment(pid, Sent(ok=True, extrinsic="1-1", block=1, message=""))
    pid = funding.begin_payment("tao", DEST, {"rao": 1})  # the earlier one is settled
    assert funding.forget_pending() == 1  # the user checked what happened to this one
    funding.begin_payment("tao", DEST, {"rao": 1})
    assert (tmp_path / "payments.jsonl").stat().st_mode & 0o077 == 0


def test_wait_for_credit_matches_this_payment():
    rows = [{"asset": "GAMMA131", "amount": "25", "status": "waiting_price", "created_at": "2026-01-01T00:00:00Z"}]
    clock = iter(range(0, 10_000, 10))
    calls = []

    def deposits():
        calls.append(1)
        if len(calls) == 3:
            rows[0]["status"] = "credited"
        return {"deposits": rows}

    row = funding.wait_for_credit(deposits, asset="GAMMA131", amount="25.000000000", since=0, timeout_s=300,
                                  sleep=lambda s: None, now=lambda: next(clock))
    assert row["status"] == "credited" and len(calls) == 3
    assert funding.wait_for_credit(lambda: {"deposits": []}, asset="GAMMA131", amount="25", since=0, timeout_s=30,
                                   sleep=lambda s: None, now=lambda: next(clock)) is None


# ---------------------------------------------------------------- against the backend

pytest.importorskip("unidroid_backend")
sr25519 = pytest.importorskip("sr25519")

from test_backend_e2e import api_key, backend, run, signup  # noqa: E402,F401


@pytest.fixture()
def funded_backend(backend, monkeypatch):  # noqa: F811
    from unidroid_backend import config
    from unidroid_backend.protocol import ss58_encode

    master = ss58_encode(sr25519.pair_from_seed(b"\x07" * 32)[0])
    for k, v in {"DEPOSIT_MASTER_SS58": master, "WATCH_TAO": "credit", "WATCH_GAMMA": "credit"}.items():
        monkeypatch.setenv(f"UNIDROID_{k}", v)
    config.get_settings.cache_clear()
    chain = FakeChain()
    monkeypatch.setattr(funding, "load_wallet", lambda name, hotkey, path: object())
    monkeypatch.setattr(funding, "wallet_addresses", lambda w: (COLD, HOT))
    chain.networks = []

    def sdk_chain(network, coldkey):
        chain.networks.append(network)
        return chain

    monkeypatch.setattr(funding, "SdkChain", sdk_chain)
    return backend[0], chain


def test_fund_gamma_end_to_end(funded_backend):
    client, chain = funded_backend
    user = signup(client, "payer@x.test")
    run("auth", "login", "--key", api_key(client, user["token"]))
    address = client.get("/v1/account/deposit-info", headers={"Authorization": f"Bearer {user['token']}"}).json()
    dest = next(a["address"] for a in address["assets"] if a["asset"].startswith("GAMMA"))
    deposit = run("account", "deposit").output
    assert dest in deposit and "Gamma (subnet 131)" in deposit and "udcli account fund --gamma" in deposit

    out = run("account", "fund", "--gamma", "25", "--yes", "--wait", "0").output
    [(kind, rao, min_out, to, units, shielded)] = chain.sent
    assert kind == "mint_and_send" and to == dest and units == 25 * GAMMA and min_out == units + MIN_GAMMA
    assert shielded and "Sent" in out and "100-2" in out
    assert chain.networks == [client.get("/v1/platform").json()["network"]]  # the network Unidroid runs on

    # A failed payment is reported as such, and frees the way for the next one.
    chain.result = Sent(ok=False, extrinsic=None, block=None, message="SlippageTooHigh")
    out = run("account", "fund", "--gamma", "5", "--yes", "--wait", "0", ok=False)
    assert out.exit_code == 1 and "SlippageTooHigh" in str(out.exception) + out.output

    # TAO from the wallet goes to the same address.
    chain.result = Sent(ok=True, extrinsic="101-1", block=101, message="")
    run("account", "fund", "--tao", "0.5", "--yes", "--wait", "0")
    assert chain.sent[-1] == ("send_tao", dest, RAO // 2)

    # --from-deposit sends what is already in the user's deposit, without minting.
    chain.dep = (COLD, 2 * GAMMA)
    run("account", "fund", "--gamma", "2", "--from-deposit", "--yes", "--wait", "0")
    assert chain.sent[-1] == ("send_gamma", dest, 2 * GAMMA)

    with pytest.raises(AssertionError):
        run("account", "fund", "--yes")  # neither --gamma nor --tao

    # A connection lost mid-submit: the outcome is unknown, so the next payment is refused until checked.
    def lost(*a, **k):
        raise ConnectionError("websocket closed")

    chain.send_tao = lost
    out = run("account", "fund", "--tao", "0.5", "--yes", "--wait", "0", ok=False)
    assert out.exit_code == 1 and "outcome is unknown" in str(out.exception)
    out = run("account", "fund", "--gamma", "1", "--yes", "--wait", "0", ok=False)
    assert "outcome is unknown" in str(out.exception) and len(chain.sent) == 4  # nothing new was built
    assert "Cleared 1" in run("account", "fund", "--forget-pending").output
    run("account", "fund", "--gamma", "1", "--yes", "--wait", "0")
    assert len(chain.sent) == 5


def test_fund_under_the_minimum_asks_first(funded_backend):
    from typer.testing import CliRunner

    from unidroid_cli import cli

    client, chain = funded_backend
    user = signup(client, "small@x.test")
    run("auth", "login", "--key", api_key(client, user["token"]))
    assert "Minimum deposit $20.00" in run("account", "deposit").output

    declined = CliRunner().invoke(cli.app, ["account", "fund", "--gamma", "5", "--wait", "0"], input="n\n")
    assert declined.exit_code != 0 and "under the $20.00 minimum" in declined.output
    assert chain.sent == []  # nothing was built or signed

    out = run("account", "fund", "--gamma", "25", "--yes", "--wait", "0").output
    assert "minimum" not in out and len(chain.sent) == 1

