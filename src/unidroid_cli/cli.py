"""udcli - the Unidroid command line."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import click
import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from . import __version__, agent, bench, checks, compare, config, hfrepo, protocol, wallet
from .http import Api, ApiError

console = Console()
err = Console(stderr=True)

STATE: dict = {"api_url": None, "api_key": None}
_AUTH_FLAGS = {"--api-key": "api_key", "--api-url": "api_url"}


class _AuthGroup(TyperGroup):
    """Accept --api-key and --api-url anywhere, including after a subcommand."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if ctx.parent is None:
            STATE["api_url"] = None
            STATE["api_key"] = None
            args = _take_auth_flags(args)
        return super().parse_args(ctx, args)


def _take_auth_flags(args: list[str]) -> list[str]:
    cleaned: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        name = _AUTH_FLAGS.get(arg)
        if name is None:
            for flag, flag_name in _AUTH_FLAGS.items():
                prefix = flag + "="
                if arg.startswith(prefix):
                    STATE[flag_name] = arg[len(prefix):]
                    break
            else:
                cleaned.append(arg)
            i += 1
            continue
        if i + 1 >= len(args):
            raise click.UsageError(f"Option {arg!r} requires a value.")
        STATE[name] = args[i + 1]
        i += 2
    return cleaned


_CONTEXT = {"help_option_names": ["-h", "--help"]}

app = typer.Typer(cls=_AuthGroup, help="Unidroid: robotics model challenges on Bittensor.", no_args_is_help=True,
                  pretty_exceptions_enable=False, context_settings=_CONTEXT)
account_app = typer.Typer(help="Balance, ledger, coldkey and API keys.", no_args_is_help=True,
                          context_settings=_CONTEXT)
keys_app = typer.Typer(help="Manage API keys.", no_args_is_help=True, context_settings=_CONTEXT)
hf_app = typer.Typer(help="Hugging Face read token used by the platform and validators.", no_args_is_help=True,
                     context_settings=_CONTEXT)
challenge_app = typer.Typer(help="Browse challenges and leaderboards.", no_args_is_help=True,
                            context_settings=_CONTEXT)
bench_app = typer.Typer(help="BenchHub: download, upload, link EnvHub environments and cache benchmark bundles.",
                        no_args_is_help=True,
                        context_settings=_CONTEXT)
cache_app = typer.Typer(help="Local BenchHub cache.", no_args_is_help=True, context_settings=_CONTEXT)
eval_app = typer.Typer(help="Evaluate a model locally with a challenge's evaluator image.", no_args_is_help=True,
                       context_settings=_CONTEXT)
app.add_typer(account_app, name="account")
account_app.add_typer(keys_app, name="api-keys")
app.add_typer(hf_app, name="hf")
app.add_typer(challenge_app, name="challenge")
app.add_typer(bench_app, name="bench")
bench_app.add_typer(cache_app, name="cache")
app.add_typer(eval_app, name="eval")
submissions_app = typer.Typer(help="Your submissions and what validators reported.", context_settings=_CONTEXT)
app.add_typer(submissions_app, name="submissions")
agent_app = typer.Typer(help="brain-comm submissions: the weight hashes in agent.yaml.", no_args_is_help=True,
                        context_settings=_CONTEXT)
app.add_typer(agent_app, name="agent")
validator_app = typer.Typer(help="Validator accounts: pending submissions and fetching one with every hash checked.",
                            no_args_is_help=True, context_settings=_CONTEXT)
app.add_typer(validator_app, name="validator")

TAO = 1_000_000_000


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


@app.callback()
def _global(
    api_url: Optional[str] = typer.Option(
        None, "--api-url", envvar="UNIDROID_API_URL",
        help="API URL for this run. Can be placed on any command."),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", envvar="UNIDROID_API_KEY",
        help="API key for this run (unidroid_...). Use another account, or skip `udcli login`. "
             "Can be placed on any command."),
) -> None:
    # Explicit flags are applied in _AuthGroup before parsing. These values are the env vars
    # when the flags were omitted, and must not replace a flag already taken from the command.
    if api_url and not STATE["api_url"]:
        STATE["api_url"] = api_url
    if api_key and not STATE["api_key"]:
        STATE["api_key"] = api_key


@app.command()
def version() -> None:
    """Show the udcli version."""
    console.print(f"udcli {__version__}")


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


# ------------------------------------------------------------------ account

@account_app.command("balance")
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
        console.print("Register a coldkey first: [bold]udcli account register-coldkey --wallet <name>[/bold]")
    for tier in data.get("bonus_tiers") or []:
        console.print(f"Bonus: deposit ≥ {tier['min_tao']} TAO → {tier['multiplier']}x credit")
    console.print("Then claim with the extrinsic id:")
    console.print("  udcli account claim <block-index>     # e.g. 9092713-0006")


@account_app.command("ledger")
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


@account_app.command("claim")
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


@account_app.command("register-coldkey")
def register_coldkey(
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


@account_app.command("remove-coldkey")
def remove_coldkey(
    coldkey: Optional[str] = typer.Argument(None, help="SS58 address to unregister."),
    wallet_name: Optional[str] = typer.Option(None, "--wallet", help="Bittensor wallet; uses its coldkey address."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
) -> None:
    """Unregister a coldkey. Later transfers from it no longer credit this account."""
    if coldkey and wallet_name:
        raise typer.BadParameter("Pass the SS58 address or --wallet, not both.")
    ss58 = wallet.coldkey_address(wallet_name, wallet_path) if wallet_name else coldkey
    if not ss58:
        raise typer.BadParameter("Pass the coldkey SS58 address, or --wallet.")
    api().delete(f"/v1/account/coldkeys/{quote(ss58, safe='')}")
    console.print(f"[green]Coldkey {ss58} removed.[/green]")


@keys_app.command("list")
def keys_list() -> None:
    table = Table("id", "name", "prefix", "created", "expires", "revoked")
    for k in api().get("/v1/account/api-keys"):
        table.add_row(str(k["id"]), k["name"], k["prefix"] + "...",
                      local_time(k["created_at"]), local_time(k["expires_at"]), "yes" if k["revoked"] else "")
    console.print(table)


@keys_app.command("create")
def keys_create(name: str = typer.Option(...),
                expires_in_days: Optional[int] = typer.Option(None)) -> None:
    key = api().post("/v1/account/api-keys", json={"name": name, "expires_in_days": expires_in_days})
    console.print(f"[green]Created[/green] {key['name']}:\n{key['key']}\n"
                  "[yellow]Store it now; it cannot be shown again.[/yellow]")


@keys_app.command("revoke")
def keys_revoke(key_id: int) -> None:
    """Stop a key from authenticating. It stays in the list until deleted."""
    api().post(f"/v1/account/api-keys/{key_id}/revoke")
    console.print(f"Revoked API key {key_id}.")


@keys_app.command("delete")
def keys_delete(key_id: int) -> None:
    """Revoke a key if it is still active, then remove it."""
    api().delete(f"/v1/account/api-keys/{key_id}")
    console.print(f"Deleted API key {key_id}.")


# ------------------------------------------------------------------ Hugging Face

@hf_app.command("set-token")
def hf_set_token(token: Optional[str] = typer.Option(None, "--token", help="Prompted (hidden) if omitted.")) -> None:
    """Save a Hugging Face read token. Use a fine-grained, read-only token scoped to your submitted repos:
    it is passed to validators so they can download your model at the pinned commit."""
    token = token or typer.prompt("Hugging Face read token", hide_input=True)
    data = api().put("/v1/account/hf-token", json={"token": token})
    console.print(f"[green]Saved[/green] token for Hugging Face user {data['hf_username']}.")


@hf_app.command("status")
def hf_status() -> None:
    data = api().get("/v1/account/hf-token")
    if data["set"]:
        console.print(f"Token set for {data['hf_username']} (updated {local_time(data['updated_at'])}).")
    else:
        console.print("No token saved (only public repos can be submitted).")


@hf_app.command("push")
def hf_push(
    path: Path = typer.Option(Path("."), "--path", help="Submission folder; its weights/ is pushed."),
    hf_repo: str = typer.Option(..., "--hf-repo", help="owner/name on Hugging Face (created private if missing)."),
    hf_token: Optional[str] = typer.Option(None, "--hf-token", envvar="HF_TOKEN",
                                           help="Write token (defaults to `hf auth login`). Stays on this machine."),
    public_repo: bool = typer.Option(False, "--public-repo"),
) -> None:
    """Push weights/ to Hugging Face so the repo holds exactly the files hashed in agent.yaml."""
    _, config = agent.read_agent(path)
    local = agent.hash_weights(path, _hash_progress)
    diff = agent.weights_diff(agent.declared_weights(config), local)
    if diff:
        _report(diff + ["run `udcli agent hash` first"])
    token = hfrepo.local_token(hf_token)
    if not token:
        raise ApiError(401, "pass --hf-token, set HF_TOKEN or run `hf auth login`")
    sha = hfrepo.push_weights(hf_repo, {p: path / agent.WEIGHTS_DIR / p for p in local}, token,
                              private=not public_repo)
    console.print(f"[green]Pushed[/green] {len(local)} files to {hf_repo} at commit {sha}.")


@hf_app.command("remove")
def hf_remove() -> None:
    api().delete("/v1/account/hf-token")
    console.print("Hugging Face token removed.")


# ------------------------------------------------------------------ challenges

def pick_challenge(client: Api, challenge_id: str | None) -> dict:
    if challenge_id:
        return client.get(f"/v1/challenges/{challenge_id}")
    open_ = [c for c in client.get("/v1/challenges", params={"status": "active"}) if c["accepting_submissions"]]
    if len(open_) == 1:
        return client.get(f"/v1/challenges/{open_[0]['id']}")
    ids = ", ".join(c["id"] for c in open_) or "none"
    raise ApiError(400, f"pass --challenge (challenges accepting submissions: {ids})")


@challenge_app.command("list")
def challenge_list(all_: bool = typer.Option(False, "--all", help="Include upcoming and finished."),
                   as_json: bool = typer.Option(False, "--json")) -> None:
    rows = api(require_key=False).get("/v1/challenges", params=None if all_ else {"status": "active"})
    if as_json:
        return emit_json(rows)
    table = Table("id", "name", "status", "brain", "robot", "period", "uploads close", "fee")
    for c in rows:
        table.add_row(c["id"], c["name"], c.get("status", ""), brain_label(c.get("brain")),
                      robots_label(c.get("robots")), c["current_period"], local_time(c["eval_start"]), tao(c["fee_rao"]))
    console.print(table)


def brain_label(brain: Optional[dict]) -> str:
    if not brain:
        return "-"
    kind = brain.get("model_type_name") or str(brain.get("model_type") or "").upper()
    return f"{brain['name']} ({kind})"


def robots_label(robots: Optional[list]) -> str:
    return ", ".join(" ".join(x for x in (r.get("robot"), r.get("robot_type")) if x) for r in robots or []) or "-"


def eval_summary(text: Optional[str], revealed: bool = True) -> str:
    if not revealed:
        return "hidden until Reward"
    if not text:
        return "none"
    lines = [line for line in text.splitlines() if line.strip()]
    return f"YAML ({len(lines)} lines)"


@challenge_app.command("show")
def challenge_show(challenge_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    c = api(require_key=False).get(f"/v1/challenges/{challenge_id}")
    if as_json:
        return emit_json(c)
    console.print(f"[bold]{c['name']}[/bold] ({c['id']}) - period: {c['current_period']}")
    brain = c.get("brain")
    console.print(f"  brain         {brain_label(brain)}" + (f" - {brain['id']}" if brain else ""))
    if brain:
        dim = f", {brain['action_dim']}-D" if brain.get("action_dim") else ""
        console.print(f"  checkpoint    {brain.get('checkpoint_format') or '-'}; base {brain.get('base_checkpoint') or '-'}; "
                      f"actions {brain.get('action_space') or '-'}{dim}")
        console.print("  submit with   " + ("a submission folder: udcli submit --path ... (bundle mode)"
                                         if _mode(c) == "bundle" else "a Hugging Face repo: udcli submit --hf-repo ..."))
    console.print(f"  robot         {robots_label(c.get('robots'))}")
    console.print(f"  simulation    {c.get('simulation') or '-'}")
    for f in ("contest_start", "submit_start", "eval_start", "review_start", "reward_start", "reward_end"):
        console.print(f"  {f:<14} {local_time(c[f])}")
    fee = c.get("fee_schedule") or {}
    fee_line = f"  fee           {tao(c['fee_rao'])} for your next upload"
    if fee:
        fee_line += (f" (base {tao(fee['base_rao'])}, max {tao(fee['max_rao'])}, "
                     f"back to base {fee['decay_hours']:g}h after your last upload to this challenge)")
    console.print(f"{fee_line}; podium split {c['podium_split']}")
    if c.get("test_mode"):
        console.print("  test mode     on; only whitelisted accounts can submit")
    console.print(f"  task repo     {c.get('task_repo', '-')}")
    console.print(f"  eval repo     {c.get('eval_repo', '-')}")
    console.print(f"  public eval   {eval_summary(c.get('public_eval'))}")
    console.print(f"  private eval  {eval_summary(c.get('private_eval'), c.get('private_eval_revealed', False))}")
    console.print(f"  private sha   {c.get('private_eval_sha256', '-')}")
    for b in c.get("benchmarks", []):
        console.print(f"  benchmark     {b.get('visibility', '-')}: {b['id']} - {b['access']['rule']}",
                      markup=False)


@challenge_app.command("leaderboard")
def challenge_leaderboard(challenge_id: str, phase: Optional[str] = typer.Option(None, help="public|private"),
                          as_json: bool = typer.Option(False, "--json")) -> None:
    data = api(require_key=False).get(f"/v1/challenges/{challenge_id}/leaderboard",
                                      params={"phase": phase} if phase else None)
    if as_json:
        return emit_json(data)
    table = Table("rank", "hotkey", "repo", "score", "validators", "submitted", title=f"{data['phase']} leaderboard")
    for r in data["rows"]:
        table.add_row(str(r["rank"]), r["hotkey"][:12] + "...", f"{r['hf_repo']}@{r['commit_sha'][:8]}",
                      f"{r['score']:.4f}", str(r["validators"]), local_time(r["submitted_at"]))
    console.print(table)


# ------------------------------------------------------------------ check / submit

def _remote_problems(snapshot: hfrepo.RepoSnapshot, rules: dict, token: str | None) -> list[str]:
    cfg = None
    if rules.get("config_required_keys"):
        cfg = hfrepo.read_json_file(snapshot.repo, snapshot.commit_sha, rules.get("config_file", "config.json"), token)
    return checks.check([(f.path, f.size) for f in snapshot.files], rules, cfg)


def _report(problems: list[str]) -> None:
    if problems:
        for p in problems:
            err.print(f"[red]x[/red] {p}")
        raise typer.Exit(1)
    console.print("[green]All checks passed.[/green]")


def _hash_progress(path: str, done: int, total: int) -> None:
    console.print(f"  hashing {done}/{total} weights/{path}", markup=False, highlight=False)


def _mode(ch: dict) -> str:
    return (ch.get("brain") or {}).get("submission_mode") or "hf"


def _check_submission_folder(path: Path, ch: dict | None, *, hash_weights: bool = True) -> agent.Report:
    report = agent.check(path, hash_weights_too=hash_weights, progress=_hash_progress)
    if ch is not None and _mode(ch) != "bundle":
        report.problems.append(f"{ch['id']} takes Hugging Face submissions, not brain-comm bundles: "
                               "use `udcli submit --hf-repo`")
    for name in report.skipped:
        console.print(f"[yellow]not in the bundle:[/yellow] {name}", highlight=False)
    if report.bundle:
        size = sum(p.stat().st_size for _, p in report.bundle)
        weights = sum(w.size for w in report.local.values())
        console.print(f"Bundle: {len(report.bundle)} files, {size / 1e6:.2f} MB. Weights: {len(report.local)} files, "
                      f"{weights / 1e9:.2f} GB.")
    return report


@agent_app.command("hash")
def agent_hash(
    path: Path = typer.Option(Path("."), "--path", help="The submission folder (agent.yaml, brain/, weights/)."),
    check_only: bool = typer.Option(False, "--check", help="Only compare; exit 1 when agent.yaml is out of date."),
) -> None:
    """Hash every file in weights/ and write the sha256 map into agent.yaml's `weights:` block.

    Only that block is rewritten (sorted by path); every other line and comment stays as it is.
    """
    text, config = agent.read_agent(path)
    local = agent.hash_weights(path, _hash_progress)
    declared = agent.declared_weights(config)
    diff = agent.weights_diff(declared, local)
    if check_only:
        _report(diff)
        return
    if not diff:
        console.print(f"[green]agent.yaml is up to date[/green] ({len(local)} weights files).")
        return
    for line in diff:
        console.print(f"  {line}", markup=False)
    new_text = agent.rewrite_weights_block(text, {p: w.sha256 for p, w in local.items()})
    (path / agent.AGENT_YAML).write_bytes(new_text.encode("utf-8"))
    console.print(f"[green]Wrote[/green] {len(local)} weights hashes to {path / agent.AGENT_YAML}. "
                  f"weights_digest {protocol.weights_digest({p: w.sha256 for p, w in local.items()})}")


@app.command("check")
def check_cmd(
    challenge: Optional[str] = typer.Option(None, "--challenge"),
    path: Optional[Path] = typer.Option(None, "--path", help="Check a local model or brain-comm submission folder."),
    hf_repo: Optional[str] = typer.Option(None, "--hf-repo", help="Check a Hugging Face repo."),
    revision: str = typer.Option("main", "--revision"),
    hf_token: Optional[str] = typer.Option(None, "--hf-token", envvar="HF_TOKEN"),
    offline: bool = typer.Option(False, "--offline", help="Skip the challenge lookup (submission folders only)."),
) -> None:
    """Check required files, config schema and size. A folder with agent.yaml and weights/ is checked as a
    brain-comm submission: layout, schema, weight hashes and the bundle rules."""
    if path and agent.is_submission(path):
        ch = None if offline else pick_challenge(api(require_key=False), challenge)
        _report(_check_submission_folder(path, ch).problems)
        return
    ch = pick_challenge(api(require_key=False), challenge)
    rules = checks.challenge_rules(ch)
    if path:
        _report(checks.check(checks.local_files(path), rules, checks.local_config(path, rules)))
    elif hf_repo:
        token = hfrepo.local_token(hf_token)
        snap = hfrepo.resolve(hf_repo, revision, token)
        console.print(f"{hf_repo}@{revision} -> commit {snap.commit_sha} ({len(snap.files)} files, "
                      f"{snap.total_bytes / 1e9:.2f} GB), manifest {snap.manifest_hash}")
        _report(_remote_problems(snap, rules, token))
    else:
        raise ApiError(400, "pass --path or --hf-repo")


def _terms_and_fee(client: Api, ch: dict, yes: bool) -> None:
    terms = client.get("/v1/platform")["terms"]
    console.print(f"\n[bold]Publication terms[/bold] ({terms['id']}):\n{terms['text']}\n")
    if not yes and not typer.confirm("Accept the terms and submit?"):
        raise typer.Exit(1)
    fs = ch.get("fee_schedule") or {}
    if fs and ch["fee_rao"] > fs["base_rao"]:
        note = f" It falls back to {tao(fs['base_rao'])} {fs['decay_hours']:g}h after your last upload to this challenge."
    elif fs and fs["max_rao"] > fs["base_rao"]:
        note = f" Uploading again within {fs['decay_hours']:g}h costs up to {tao(fs['max_rao'])}."
    else:
        note = ""
    console.print(f"Submission fee: [bold]{tao(ch['fee_rao'])}[/bold] (charged from your platform balance).{note}")


def _open_challenge(client: Api, challenge: str | None) -> dict:
    ch = pick_challenge(client, challenge)
    if not ch["accepting_submissions"]:
        if ch.get("test_mode") and ch["current_period"] in ("contest", "submit"):
            raise ApiError(403, f"{ch['id']} is in test mode; only whitelisted accounts can submit")
        raise ApiError(409, f"{ch['id']} is in its {ch['current_period']} period; uploads are closed")
    return ch


@app.command()
def submit(
    hf_repo: str = typer.Option(..., "--hf-repo", help="owner/name on Hugging Face."),
    revision: str = typer.Option("main", "--revision", help="Branch, tag or commit; pinned to a commit SHA."),
    challenge: Optional[str] = typer.Option(None, "--challenge"),
    path: Optional[Path] = typer.Option(
        None, "--path", help="brain-comm submission folder (agent.yaml, brain/, train/, weights/). weights/ goes to "
                             "--hf-repo, the rest is uploaded to Unidroid as a hashed ZIP."),
    skip_upload: bool = typer.Option(False, "--skip-upload",
                                     help="With --path: weights/ is already at --revision; do not push it."),
    write_hashes: bool = typer.Option(False, "--write-hashes",
                                      help="With --path: update agent.yaml's weights hashes without asking."),
    public_repo: bool = typer.Option(False, "--public-repo", help="Create --hf-repo as public (default private)."),
    hf_read_token: Optional[str] = typer.Option(
        None, "--hf-read-token", envvar="UNIDROID_HF_READ_TOKEN",
        help="With --path: read-only token validators use for this submission (default: `udcli hf set-token`). "
             "Sent to Unidroid; never printed."),
    wallet_name: str = typer.Option("miner", "--wallet-name"),
    wallet_hotkey: str = typer.Option("default", "--wallet-hotkey"),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
    hf_token: Optional[str] = typer.Option(None, "--hf-token", envvar="HF_TOKEN",
                                           help="Local token to read (and with --path, write) the repo "
                                                "(defaults to `hf auth login`). Never sent to Unidroid."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Accept the publication terms without prompting."),
) -> None:
    """Submit a Hugging Face model (pinned commit) signed with your hotkey.

    With --path, submit a brain-comm folder: hash weights/ into agent.yaml, push weights/ to --hf-repo, pin the
    commit, check it against agent.yaml, then upload the rest as a deterministic ZIP.
    """
    client = api()
    ch = _open_challenge(client, challenge)
    if path is not None:
        return _submit_bundle(client, ch, path, hf_repo, revision, skip_upload=skip_upload,
                              write_hashes=write_hashes, private=not public_repo, local_token=hf_token,
                              read_token=hf_read_token, wallet_args=(wallet_name, wallet_hotkey, wallet_path), yes=yes)
    if _mode(ch) == "bundle":
        raise ApiError(409, f"{ch['id']} takes brain-comm submissions: pass --path <submission folder>")
    token = hfrepo.local_token(hf_token)
    snap = hfrepo.resolve(hf_repo, revision, token)
    console.print(f"Pinned {hf_repo}@{revision} -> commit [bold]{snap.commit_sha}[/bold] "
                  f"({len(snap.files)} files, {snap.total_bytes / 1e9:.2f} GB)")
    _report(_remote_problems(snap, checks.challenge_rules(ch), token))
    _terms_and_fee(client, ch, yes)

    signer = wallet.hotkey_signer(wallet_name, wallet_hotkey, wallet_path)
    payload = protocol.submission_payload(
        challenge_id=ch["id"], hotkey=signer.ss58, hf_repo=hf_repo, commit_sha=snap.commit_sha,
        manifest_hash=snap.manifest_hash, nonce=secrets.token_hex(16), timestamp=int(time.time()))
    result = client.post("/v1/submissions", json={"payload": payload,
                                                  "signature": signer.sign(protocol.canonical_json(payload))})
    console.print(f"[green]Submitted[/green] #{result['id']} to {ch['id']} as {signer.ss58}; "
                  f"fee {tao(result['fee_rao'])}. Keep {hf_repo}@{snap.commit_sha[:10]} available and unchanged "
                  "until Review is done.")


def _uploads_dir() -> Path:
    path = config.home() / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _refresh_hashes(path: Path, write: bool) -> agent.Report:
    report = _check_submission_folder(path, None)
    local = report.local
    stale = agent.weights_diff(agent.declared_weights(report.config), local) if local else []
    missing_map = [p for p in report.problems if p.startswith("weights must be a mapping")]
    others = [p for p in report.problems if p not in stale and p not in missing_map]
    if others:
        _report(others)
    if stale or missing_map:
        for line in stale:
            console.print(f"  {line}", markup=False)
        if not write and not typer.confirm("agent.yaml weights hashes are out of date. Rewrite them?"):
            raise typer.Exit(1)
        new_text = agent.rewrite_weights_block(report.agent_text, {p: w.sha256 for p, w in local.items()})
        (path / agent.AGENT_YAML).write_bytes(new_text.encode("utf-8"))
        console.print(f"[green]Updated[/green] the weights hashes in {path / agent.AGENT_YAML}.")
        report = agent.check(path, hash_weights_too=False)
        report.local = local
        _report(report.problems + agent.weights_diff(agent.declared_weights(report.config), local))
    return report


def _upload_parts(info: dict, archive: Path) -> list[dict]:
    from .http import raw_client

    part_size = info["part_size"]
    parts = []
    with archive.open("rb") as fh, raw_client() as client:
        for part in info["parts"]:
            fh.seek((part["part_number"] - 1) * part_size)
            resp = client.put(part["url"], content=fh.read(part_size))
            if resp.status_code >= 400:
                raise ApiError(resp.status_code, f"upload of part {part['part_number']} failed; "
                                                 f"resume with `udcli submissions resume {info['upload_id']}`")
            parts.append({"part_number": part["part_number"], "etag": resp.headers.get("ETag", "").strip('"')})
            console.print(f"  uploaded part {len(parts)}/{len(info['parts'])}")
    return parts


def _finish_upload(client: Api, info: dict, archive: Path, state_file: Path) -> dict:
    parts = _upload_parts(info, archive)
    result = client.post(f"/v1/submissions/bundles/{info['upload_id']}/complete", json={"parts": parts})
    state_file.unlink(missing_ok=True)
    archive.unlink(missing_ok=True)
    console.print(f"[green]Submitted[/green] #{result['id']} to {result['challenge_id']} as {result['hotkey']}; "
                  f"fee {tao(result['fee_rao'])}. Bundle sha256 {result['bundle']['sha256']}. Keep "
                  f"{result['hf_repo']}@{result['commit_sha'][:10]} available and unchanged until Review is done.")
    return result


def _submit_bundle(client: Api, ch: dict, path: Path, hf_repo: str, revision: str, *, skip_upload: bool,
                   write_hashes: bool, private: bool, local_token: str | None, read_token: str | None,
                   wallet_args: tuple, yes: bool) -> None:
    if _mode(ch) != "bundle":
        raise ApiError(409, f"{ch['id']} takes Hugging Face submissions: drop --path")
    report = _refresh_hashes(path, write_hashes)
    declared = agent.declared_weights(report.config)
    token = hfrepo.local_token(local_token)

    if skip_upload:
        snap = hfrepo.resolve(hf_repo, revision, token)
    else:
        if not token:
            raise ApiError(401, "a Hugging Face write token is needed to push weights/: pass --hf-token, set "
                                "HF_TOKEN or run `hf auth login` (or push yourself and use --skip-upload)")
        try:
            current = hfrepo.resolve(hf_repo, "main", token)
        except hfrepo.HfRepoError:
            current = None
        if current is not None and not hfrepo.weights_problems(current.files, declared, report.local):
            console.print(f"{hf_repo} main already holds these weights; not pushing.")
            sha = current.commit_sha
        else:
            size = sum(w.size for w in report.local.values()) / 1e9
            console.print(f"Pushing {len(report.local)} weights files ({size:.2f} GB) to {hf_repo} "
                          f"({'private' if private else 'public'})...")
            files = {p: path / agent.WEIGHTS_DIR / p for p in report.local}
            sha = hfrepo.push_weights(hf_repo, files, token, private=private)
        snap = hfrepo.resolve(hf_repo, sha, token)
    console.print(f"Pinned {hf_repo} -> commit [bold]{snap.commit_sha}[/bold] "
                  f"({len(snap.files)} files, {snap.total_bytes / 1e9:.2f} GB)")
    _report(hfrepo.weights_problems(snap.files, declared, report.local)
            + checks.check([(f.path, f.size) for f in snap.files], {"required_files": [],
                           **checks.challenge_rules(ch)}, None))

    agent_yaml = (path / agent.AGENT_YAML).read_bytes()
    archive = _uploads_dir() / f"bundle-{int(time.time())}-{secrets.token_hex(4)}.zip"
    bundle_sha, bundle_size = agent.write_bundle(report.bundle, archive)
    console.print(f"Bundle: {len(report.bundle)} files, {bundle_size / 1e6:.2f} MB, sha256 {bundle_sha}")
    _terms_and_fee(client, ch, yes)

    signer = wallet.hotkey_signer(*wallet_args)
    payload = protocol.bundle_submission_payload(
        challenge_id=ch["id"], hotkey=signer.ss58, hf_repo=hf_repo, commit_sha=snap.commit_sha,
        manifest_hash=snap.manifest_hash, bundle_sha256=bundle_sha, bundle_size=bundle_size,
        agent_yaml_sha256=hashlib.sha256(agent_yaml).hexdigest(), weights_digest=protocol.weights_digest(declared),
        nonce=secrets.token_hex(16), timestamp=int(time.time()))
    body = {"payload": payload, "signature": signer.sign(protocol.canonical_json(payload)),
            "agent_yaml": agent_yaml.decode("utf-8")}
    if read_token:
        body["hf_token"] = read_token
    info = client.post("/v1/submissions/bundles", json=body)
    state_file = _uploads_dir() / f"{info['upload_id']}.json"
    state_file.write_text(json.dumps({"upload_id": info["upload_id"], "archive": str(archive),
                                      "challenge_id": ch["id"]}), encoding="utf-8")
    console.print(f"Upload {info['upload_id']} started; checks passed. Uploading the bundle...")
    _finish_upload(client, info, archive, state_file)


@validator_app.command("pending")
def validator_pending(challenge: Optional[str] = typer.Option(None, "--challenge"),
                      as_json: bool = typer.Option(False, "--json")) -> None:
    """Submissions your linked hotkeys have not scored yet in each live challenge's current phase."""
    data = api().get("/v1/validator/submissions", params={"challenge_id": challenge} if challenge else None)
    if as_json:
        return emit_json(data)
    if not data["hotkeys"]:
        console.print("No linked validator hotkey: you can fetch bundles but not miners' read tokens.")
    table = Table("#", "challenge", "phase", "hotkey", "weights", "bundle", "deadline")
    for s in data["items"]:
        table.add_row(str(s["submission_id"]), s["challenge_id"], s["phase"], s["hotkey"][:10],
                      f"{s['hf_repo']}@{s['commit_sha'][:8]}",
                      f"{s['bundle']['size_bytes'] / 1e6:.1f} MB" if s["bundle"] else "-", local_time(s["deadline"]))
    console.print(table)


def _download_zip(url: str, target: Path) -> str:
    from .http import raw_client

    digest = hashlib.sha256()
    with raw_client() as client, client.stream("GET", url) as resp, target.open("wb") as out:
        if resp.status_code >= 400:
            raise ApiError(resp.status_code, "the bundle link was refused or has expired; fetch again")
        for chunk in resp.iter_bytes(1 << 20):
            out.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def _unpack(archive: Path, dest: Path, expected: list) -> list[str]:
    """Extract the ZIP and compare every entry with the hashes stored at submission. Returns the problems."""
    import zipfile

    want = {path: sha for path, sha, _ in expected}
    problems = []
    with zipfile.ZipFile(archive) as zf:
        names = [i.filename for i in zf.infolist()]
        for name in names:
            problem = agent.bundle_entry_problem(name)
            if problem:
                problems.append(problem)
        if problems:
            return problems
        for name in names:
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
            if agent.hash_file(target)[1] != want.get(name):
                problems.append(f"{name}: sha256 differs from the stored bundle")
    problems += [f"{p}: missing from the ZIP" for p in sorted(set(want) - set(names))]
    return problems


@validator_app.command("fetch")
def validator_fetch(
    submission_id: int,
    out: Path = typer.Option(..., "--out", help="Empty folder to assemble the submission in (the brain's /submission)."),
    token: bool = typer.Option(True, "--token/--no-token", help="Ask for the miner's read token (audited)."),
    skip_weights: bool = typer.Option(False, "--skip-weights", help="Fetch and check the ZIP only."),
) -> None:
    """Download one submission, check the ZIP, agent.yaml and every weights file against the signed hashes."""
    client = api()
    if out.exists() and any(out.iterdir()):
        raise ApiError(400, f"{out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    try:
        grant = client.post(f"/v1/validator/submissions/{submission_id}/access", json={"bundle": True, "token": token})
    except ApiError as exc:
        if not token or exc.status != 403:
            raise
        console.print("No linked validator hotkey; fetching without the miner's read token.")
        grant = client.post(f"/v1/validator/submissions/{submission_id}/access", json={"bundle": True, "token": False})
    problems: list[str] = []
    if grant["mode"] == "bundle":
        b = grant["bundle"]
        archive = out.parent / f".submission-{submission_id}.zip"
        try:
            sha = _download_zip(b["url"], archive)
            if sha != b["sha256"] or sha != grant["payload"].get("bundle_sha256"):
                _report([f"ZIP sha256 {sha} differs from the signed {b['sha256']}"])
            problems += _unpack(archive, out, b["files"])
        finally:
            archive.unlink(missing_ok=True)
        yaml_sha = agent.hash_file(out / agent.AGENT_YAML)[1]
        if yaml_sha != b["agent_yaml_sha256"]:
            problems.append("agent.yaml: sha256 differs from the signed hash")
        _, cfg = agent.read_agent(out)
        declared = agent.declared_weights(cfg)
        if protocol.weights_digest(declared) != b["weights_digest"]:
            problems.append("agent.yaml weights map does not match the signed weights_digest")
        console.print(f"Bundle: {len(b['files'])} files, sha256 {sha} [green]ok[/green]" if not problems
                      else "Bundle: problems found")
        weights_dir = out / agent.WEIGHTS_DIR
    else:
        declared, weights_dir = {}, out
    if not skip_weights:
        console.print(f"Downloading {grant['hf_repo']}@{grant['commit_sha'][:10]}...")
        hfrepo.download(grant["hf_repo"], grant["commit_sha"], grant["hf_token"], weights_dir)
        if grant["mode"] == "bundle":
            problems += agent.weights_diff(declared, agent.hash_weights(out, _hash_progress))
    _report(problems)
    console.print(f"[green]Ready[/green]: {out} matches what the miner signed. Run `brain-comm check {out}` in the "
                  "brain image next.")


@submissions_app.command("resume")
def submissions_resume(upload_id: str) -> None:
    """Finish an interrupted `udcli submit --path` upload (within 24 hours of starting it)."""
    client = api()
    state_file = _uploads_dir() / f"{upload_id}.json"
    if not state_file.is_file():
        raise ApiError(404, f"no local state for {upload_id} in {_uploads_dir()}")
    state = json.loads(state_file.read_text(encoding="utf-8"))
    archive = Path(state["archive"])
    info = client.get(f"/v1/submissions/bundles/{upload_id}")
    if info["status"] != "uploading":
        raise ApiError(409, f"upload {upload_id} is {info['status']}" + (f": {info['detail']}" if info["detail"] else ""))
    if not archive.is_file() or agent.hash_file(archive)[1] != info["bundle_sha256"]:
        raise ApiError(400, f"{archive} is missing or changed; start a new submission")
    _finish_upload(client, info, archive, state_file)


def _summary_text(e: Optional[dict]) -> str:
    if not e:
        return "-"
    if e["state"] != "counted":
        return e["state"]
    text = f"#{e['rank']} {e['score']:.4f} ({e['phase']})" if e["score"] is not None else f"waiting ({e['phase']})"
    return text + (f", {e['problems']} failed" if e["problems"] else "")


@submissions_app.callback(invoke_without_command=True)
def submissions(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """Your submissions. `udcli submissions show <id>` shows every validator's result."""
    if ctx.invoked_subcommand:
        return
    rows = api().get("/v1/account/submissions")
    if as_json:
        return emit_json(rows)
    published = any(s["published_repo"] for s in rows)
    table = Table("id", "challenge", "repo", "hotkey", "status", "evaluation", "fee", "submitted",
                  *(["published"] if published else []))
    for s in rows:
        table.add_row(str(s["id"]), s["challenge_id"], f"{s['hf_repo']}@{s['commit_sha'][:8]}", s["hotkey"][:10] + "...",
                      s["status"] + (f" ({s['status_reason']})" if s["status_reason"] else ""),
                      _summary_text(s.get("evaluation")), tao(s["fee_rao"]),
                      local_time(s["submitted_at"]), *([s["published_repo"] or ""] if published else []))
    console.print(table)


def _validator_name(r: dict) -> str:
    return r.get("name") or (f"uid {r['uid']}" if r.get("uid") is not None else r["hotkey"][:10] + "...")


def _pct(x: Optional[float]) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


def _print_comparison(c: compare.Comparison) -> None:
    console.print("\n[bold]Local run vs validators[/bold]")
    if c.config == "different":
        console.print("[yellow]Your run used a different eval config than validators; scores are not comparable.[/yellow]")
    elif c.config == "unknown":
        console.print("Config: no <run>/config/eval.yaml next to the results; cannot check it matched.")
    else:
        console.print("Config: [green]same public eval config as validators[/green]")
    local = "-" if c.local_score is None else f"{c.local_score:.4f}"
    platform = "-" if c.platform_score is None else f"{c.platform_score:.4f}"
    gap = "" if c.gap is None else f"  (local {c.gap:+.4f})"
    console.print(f"Score: local {local}, platform score {platform}{gap}", markup=False)
    if c.local_success_rate is not None or c.local_episodes is not None:
        episodes = "-" if c.local_episodes is None else str(c.local_episodes)
        console.print(f"Local run: success rate {_pct(c.local_success_rate)}, {episodes} episodes", markup=False)
    for v in c.validators:
        diff = "" if c.local_score is None else f"  ({c.local_score - v.score:+.4f})"
        episodes = "-" if v.episodes is None else str(v.episodes)
        console.print(f"  {v.name}: {v.score:.4f}{diff}, success rate {_pct(v.success_rate)}, {episodes} episodes",
                      markup=False)


@submissions_app.command("show")
def submissions_show(
    submission_id: int,
    compare_path: Optional[Path] = typer.Option(
        None, "--compare", help="results.json from `udcli eval local` (<run>/out/results.json) to compare."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Every validator's status, score and error on a submission, per phase, with its success rate and episode count."""
    data = api().get(f"/v1/submissions/{submission_id}")
    if as_json:
        return emit_json(data)
    ev = data["evaluation"]
    console.print(f"[bold]#{data['id']}[/bold] {data['hf_repo']}@{data['commit_sha'][:10]} on {ev['challenge_id']}  "
                  f"[{ev['counted']['state']}] {ev['counted']['detail']}", markup=False)
    if ev.get("note"):
        console.print(f"[yellow]{ev['note']}[/yellow]")
    for p in ev["phases"]:
        score = "-" if p["score"] is None else f"{p['score']:.4f} (rank {p['rank']})"
        running = ", running" if p["current"] else ""
        console.print(f"\n[bold]{p['phase']} evaluation[/bold]{running}: score {score}, {p['validators']} validator(s), "
                      f"waiting on {p['pending_validators']}")
        table = Table("validator", "status", "score", "success rate", "episodes", "evaluator", "config", "reported", "error")
        for r in p["results"]:
            evaluator = r.get("evaluator") or {}
            metrics = r.get("metrics") or {}
            cfg = "-" if not r.get("config_sha256") else "current" if r["config_sha256"] == p["config_sha256"] else "earlier"
            table.add_row(_validator_name(r), r["status"], "-" if r["score"] is None else f"{r['score']:.4f}",
                          _pct(metrics.get("success_rate")),
                          "-" if metrics.get("episodes") is None else str(int(metrics["episodes"])),
                          f"{evaluator.get('name', '')} {evaluator.get('version', '')}".strip() or "-", cfg,
                          local_time(r["created_at"]), r.get("error") or "")
        if p["results"]:
            console.print(table)
        if not p["detail_visible"] and p["results"]:
            console.print("  Success rate and episodes appear once the private config is revealed.")
    if compare_path:
        public = next((p for p in ev["phases"] if p["phase"] == "public"), None)
        if public is None:
            raise ApiError(400, f"{ev['challenge_id']} has no public evaluation to compare with")
        local = json.loads(compare_path.read_text(encoding="utf-8"))
        _print_comparison(compare.compare(local, public, compare.local_config_sha256(compare_path)))


# ------------------------------------------------------------------ BenchHub

def _access_line(v: dict) -> str:
    a = v["access"]
    colour = "green" if a["can_download"] else "red"
    return f"[{colour}]{'can download now' if a['can_download'] else 'cannot download: ' + a['reason']}[/{colour}]"


@bench_app.command("list")
def bench_list(category: Optional[str] = None,
               robot_type: Optional[str] = typer.Option(None, help="robot type"),
               visibility: Optional[str] = typer.Option(None, help="public|private"),
               search: Optional[str] = None, as_json: bool = typer.Option(False, "--json")) -> None:
    """List BenchHub benchmarks."""
    params = {k: v for k, v in {"category": category, "robot_type": robot_type,
                                "visibility": visibility, "search": search}.items() if v}
    rows = api(require_key=False).get("/v1/benchmarks", params=params)
    if as_json:
        return emit_json(rows)
    table = Table("id", "category", "robot", "source", "visibility", "state", "you")
    for b in rows:
        robot = " ".join(x for x in (b.get("robot"), b.get("robot_type")) if x) or "-"
        table.add_row(b["id"], b["category"], robot,
                      bench.source_label(b), b["visibility"], b["state"],
                      "yes" if b["access"]["can_download"] else "no")
    console.print(table)


@bench_app.command("info")
def bench_info(bench_id: str) -> None:
    """Visibility, active window and whether you can download it now."""
    client = api(require_key=False)
    v = client.get(f"/v1/benchmarks/{bench_id}")
    console.print(f"[bold]{v['id']}[/bold]  {v['visibility']}  state={v['state']}")
    if v["visibility"] == "private":
        console.print(f"  active window: {local_time(v['active_from'])} -> {local_time(v['active_until'])}")
    console.print(f"  rule: {v['access']['rule']}")
    console.print(f"  {_access_line(v)}")
    console.print(f"  source: {bench.source_label(v)}", markup=False)
    console.print(f"  sha256 {v['sha256']}  size {v['size_bytes'] / 1e6:.1f} MB")


@bench_app.command("download")
def bench_download(refs: list[str] = typer.Argument(..., help="benchmark id"),
                   force: bool = typer.Option(False, "--force"),
                   cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    """Download (and cache) bundles. Private bundles only during their active window."""
    client = api()
    root = config.bench_cache_dir(str(cache_dir) if cache_dir else None)
    for ref in refs:
        path = bench.download(client, ref, root, force=force)
        console.print(f"[green]{ref}[/green] -> {path}")


@bench_app.command("upload")
def bench_upload(folder: Path, visibility: str = typer.Option(..., help="public|private"),
                 thumbnail: Optional[Path] = typer.Option(None, "--thumbnail")) -> None:
    """Upload a bundle folder containing manifest.yaml (team/admin only). An admin reviews it."""
    if visibility not in ("public", "private"):
        raise ApiError(400, "--visibility must be public or private")
    v = bench.upload(api(), folder, visibility, thumbnail,
                     progress=lambda done, total: console.print(f"  uploaded part {done}/{total}"))
    console.print(f"[green]Uploaded[/green] {v['id']}: {v['state']}"
                  + (f" ({v['review_note']})" if v.get("review_note") else ""))


@bench_app.command("link")
def bench_link(envhub_env_id: str = typer.Argument(..., help="Nepher EnvHub environment id"),
               visibility: str = typer.Option(..., help="public|private")) -> None:
    """Register a Nepher EnvHub environment as a benchmark (admin only).

    The bundle stays on EnvHub. Its manifest.yaml becomes the BenchHub record, and BenchHub pins
    the current sha256. You need no Nepher API key.
    """
    if visibility not in ("public", "private"):
        raise ApiError(400, "--visibility must be public or private")
    v = bench.link(api(), envhub_env_id, visibility)
    console.print(f"[green]Linked[/green] {v['id']} -> EnvHub {envhub_env_id}: "
                  f"{v['state']}, sha256 {v['sha256'][:12]}")


@bench_app.command("status")
def bench_status(bench_id: Optional[str] = typer.Argument(None)) -> None:
    """Review status of your uploads."""
    rows = [r for r in api().get("/v1/account/benchmark-uploads") if not bench_id or r["id"] == bench_id]
    table = Table("benchmark", "source", "requested", "state", "window", "note")
    for r in rows:
        window = f"{local_time(r['active_from'])} -> {local_time(r['active_until'])}" if r["active_from"] else ""
        table.add_row(r["id"], bench.source_label(r), r["visibility"], r["state"], window, r["review_note"])
    console.print(table)


@cache_app.command("list")
def cache_list(cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    table = Table("benchmark", "size", "path")
    for e in bench.cache_entries(config.bench_cache_dir(str(cache_dir) if cache_dir else None)):
        table.add_row(e["benchmark_id"], f"{e['disk_bytes'] / 1e6:.1f} MB", e["path"])
    console.print(table)


@cache_app.command("info")
def cache_info(cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    root = config.bench_cache_dir(str(cache_dir) if cache_dir else None)
    entries = bench.cache_entries(root)
    console.print(f"{root}: {len(entries)} bundles, {sum(e['disk_bytes'] for e in entries) / 1e9:.2f} GB")


@cache_app.command("clear")
def cache_clear(bench_id: Optional[str] = typer.Argument(None),
                cache_dir: Optional[Path] = typer.Option(None, "--cache-dir")) -> None:
    removed = bench.cache_clear(config.bench_cache_dir(str(cache_dir) if cache_dir else None), bench_id)
    console.print(f"Removed {removed} cached benchmark(s).")


# ------------------------------------------------------------------ eval local

def docker_command(image: str, model: Path, benches: dict[str, Path], out: Path, cfg: Path, gpus: str,
                   stage: Optional[str] = None) -> list[str]:
    """Same sandbox as the validator. With a split stage, only that stage's mounts are given."""
    cmd = ["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--read-only", "--tmpfs", "/tmp:rw,exec,size=16g", "--shm-size", "8g", "-e", "HOME=/tmp"]
    run = out.parent.resolve()
    bench_mounts = [f"{path.resolve()}:/benchmark/{bench_id}:ro" for bench_id, path in benches.items()]
    mounts = {
        None: [f"{model.resolve()}:/model:ro", f"{out.resolve()}:/out", f"{cfg.resolve()}:/config:ro", *bench_mounts],
        "prepare": [f"{cfg.resolve()}:/config:ro", *bench_mounts, f"{run / 'inputs'}:/inputs"],
        "predict": [f"{model.resolve()}:/model:ro", f"{run / 'inputs'}:/inputs:ro", f"{run / 'predictions'}:/predictions"],
        "score": [f"{cfg.resolve()}:/config:ro", *bench_mounts, f"{run / 'predictions'}:/predictions:ro",
                  f"{out.resolve()}:/out"],
    }[stage]
    for m in mounts:
        cmd += ["-v", m]
    if stage:
        cmd += ["-e", f"UNIDROID_STAGE={stage}"]
    if gpus:
        cmd += ["--gpus", gpus]
    return cmd + [image]


@eval_app.command("local")
def eval_local(
    challenge: Optional[str] = typer.Option(None, "--challenge"),
    path: Optional[Path] = typer.Option(None, "--path", help="Local model folder."),
    hf_repo: Optional[str] = typer.Option(None, "--hf-repo"),
    revision: str = typer.Option("main", "--revision"),
    hf_token: Optional[str] = typer.Option(None, "--hf-token", envvar="HF_TOKEN"),
    image: Optional[str] = typer.Option(None, "--image", help="Evaluator container image."),
    gpus: str = typer.Option("all", "--gpus", help="Docker --gpus value; empty for CPU."),
    out_dir: Optional[Path] = typer.Option(None, "--out"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the docker command only."),
) -> None:
    """Run an evaluator image with the public eval config. Linked benchmarks are mounted for the image."""
    client = api()
    ch = pick_challenge(client, challenge)
    public_eval = ch.get("public_eval") or ""
    if not isinstance(public_eval, str) or not public_eval.strip():
        raise ApiError(400, f"{ch['id']} has no public evaluation to run locally")
    public = [b for b in ch.get("benchmarks") or [] if b.get("visibility") == "public"]
    if not image:
        raise ApiError(400, "pass --image; the challenge stores an eval repo, not a container image")
    benches = {b["id"]: bench.download(client, b["id"],
                                                 config.bench_cache_dir()) for b in public}
    if path:
        model = path
    elif hf_repo:
        from huggingface_hub import snapshot_download

        token = hfrepo.local_token(hf_token)
        snap = hfrepo.resolve(hf_repo, revision, token)
        model = config.home() / "models" / hf_repo.replace("/", "__") / snap.commit_sha
        snapshot_download(hf_repo, revision=snap.commit_sha, token=token or False, local_dir=model)
    else:
        raise ApiError(400, "pass --path or --hf-repo")
    out = out_dir or Path(f"udcli-eval-{ch['id']}-{int(time.time())}")
    cfg = out / "config"
    (out / "out").mkdir(parents=True, exist_ok=True)
    cfg.mkdir(parents=True, exist_ok=True)
    # Bytes, not text: the config sha256 must match the platform's on Windows too.
    (cfg / "eval.yaml").write_bytes(public_eval.encode("utf-8"))
    cmds = [docker_command(image, model, benches, out / "out", cfg, gpus, None)]
    for cmd in cmds:
        typer.echo(subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd))
    if dry_run:
        return
    if not shutil.which("docker"):
        raise ApiError(400, "docker is not installed or not on PATH")
    code = 0
    for cmd in cmds:
        code = subprocess.call(cmd)
        if code != 0:
            break
    results_path = out / "out" / "results.json"
    if code != 0 or not results_path.is_file():
        raise ApiError(1, f"evaluator failed (exit code {code}); see the output above")
    results = json.loads(results_path.read_text(encoding="utf-8"))
    console.print(f"[green]Score {results.get('score')}[/green]  metrics={results.get('metrics')}  ({results_path})")
    console.print(f"Compare with validators: udcli submissions show <submission-id> --compare {results_path}",
                  markup=False)


def main() -> None:
    try:
        app()
    except ApiError as exc:
        err.print(f"[red]Error:[/red] {exc.detail}")
        raise SystemExit(1) from None
    except (wallet.WalletError, bench.BenchError, hfrepo.HfRepoError) as exc:
        err.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1) from None
    except agent.AgentError as exc:
        for problem in exc.problems:
            err.print(f"[red]x[/red] {problem}", markup=True, highlight=False)
        raise SystemExit(1) from None
