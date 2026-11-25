"""udcli validator: pending submissions and fetching one with every hash checked."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Optional

import typer
from rich.table import Table

from .. import agent, hfrepo, protocol, wallet
from .._common import api, console, emit_json, err, group, hash_progress, local_time, report
from ..http import ApiError

app = group("Validator accounts: pending submissions and fetching one with every hash checked.")


@app.command("pending")
def validator_pending(challenge: Optional[str] = typer.Option(None, "--challenge"),
                      phase: Optional[str] = typer.Option(None, "--phase", help="public or private"),
                      as_json: bool = typer.Option(False, "--json")) -> None:
    """Submissions your linked hotkeys have not scored yet in each live challenge's current phase.

    Uses your API key only (read-only, no tokens or links). Lists active challenges only.
    """
    if phase not in (None, "public", "private"):
        raise ApiError(400, "--phase must be public or private")
    params = {k: v for k, v in (("challenge_id", challenge), ("phase", phase)) if v}
    data = api().get("/v1/validator/submissions", params=params or None)
    if as_json:
        return emit_json(data)
    if not data["hotkeys"]:
        console.print("No linked validator hotkey: udcli validator fetch needs one (it signs the request).")
    for c in data.get("challenges", []):
        state = f"{c['current_phase']} phase until {local_time(c['phase_ends'])}" if c["current_phase"] else "no evaluation phase open"
        console.print(f"{c['challenge_id']}: {state}; {c['pending_count']} pending")
    table = Table("#", "challenge", "phase", "hotkey", "weights", "bundle", "deadline")
    for s in data["items"]:
        table.add_row(str(s["submission_id"]), s["challenge_id"], s["phase"], s["hotkey"][:10],
                      f"{s['hf_repo']}@{s['commit_sha'][:8]}",
                      f"{s['bundle']['size_bytes'] / 1e6:.1f} MB" if s["bundle"] else "-", local_time(s["deadline"]))
    console.print(table)


def _download_zip(url: str, target: Path) -> str:
    from ..http import raw_client

    digest = hashlib.sha256()
    with raw_client() as client, client.stream("GET", url) as resp, target.open("wb") as out:
        if resp.status_code >= 400:
            raise ApiError(resp.status_code, "the bundle link was refused or has expired; fetch again")
        for chunk in resp.iter_bytes(1 << 20):
            out.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def _unpack(archive: Path, dest: Path, expected: list) -> list[str]:
    """Extract the ZIP safely and compare every entry with the hashes stored at submission."""
    import zipfile

    want = {path: sha for path, sha, _ in expected}
    problems = []
    seen_lower: set[str] = set()
    root = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        infos = zf.infolist()
        names = [i.filename for i in infos]
        for info in infos:
            name = info.filename
            if name.endswith("/"):
                problems.append(f"{name}: directory entries are not allowed")
                continue
            problem = agent.bundle_entry_problem(name)
            if problem:
                problems.append(problem)
            if name.lower() in seen_lower:
                problems.append(f"{name}: two entries differ only by case")
            seen_lower.add(name.lower())
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                problems.append(f"{name}: symlinks are not allowed")
            if info.flag_bits & 0x1:
                problems.append(f"{name}: encrypted entries are not allowed")
            if info.compress_type != zipfile.ZIP_STORED or info.compress_size != info.file_size:
                problems.append(f"{name}: entries must be stored uncompressed")
            target = (root / name).resolve()
            if root not in target.parents:
                problems.append(f"{name}: path leaves the submission folder")
        if problems:
            return problems
        for info in infos:
            target = (root / info.filename).resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
            if agent.hash_file(target)[1] != want.get(info.filename):
                problems.append(f"{info.filename}: sha256 differs from the stored bundle")
    problems += [f"{p}: missing from the ZIP" for p in sorted(set(want) - set(names))]
    return problems


_HINTS = {
    401: "the hotkey signature was refused: check the hotkey and that this machine's clock is correct",
    403: "this hotkey must be linked to an activated validator account and be a validator candidate",
    404: "the submission is not in an active challenge's current evaluation phase",
}


def _fetch_one(client, signer, submission_id: int, out: Path, skip_weights: bool) -> list[str]:
    """Fetch one submission into ``out``. Returns what differs from the hashes the miner signed."""
    if out.exists() and any(out.iterdir()):
        raise ApiError(400, f"{out} is not empty")
    try:
        grant = client.signed_request(signer, "POST", f"/v1/validator/submissions/{submission_id}/fetch",
                                      {"bundle": True, "token": True})
    except ApiError as exc:
        hint = _HINTS.get(exc.status)
        raise ApiError(exc.status, f"{exc.detail} ({hint})" if hint else exc.detail) from None
    out.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    if grant["mode"] == "bundle":
        b = grant["bundle"]
        archive = out.parent / f".submission-{submission_id}.zip"
        try:
            sha = _download_zip(b["url"], archive)
            if sha != b["sha256"] or sha != grant["payload"].get("bundle_sha256"):
                return [f"ZIP sha256 {sha} differs from the signed {b['sha256']}"]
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
        hfrepo.download(
            grant["hf_repo"],
            grant["commit_sha"],
            grant["hf_token"],
            weights_dir,
            declared=declared if grant["mode"] == "bundle" else None,
        )
        if grant["mode"] == "bundle":
            problems += agent.weights_diff(declared, agent.hash_weights(out, hash_progress))
    return problems


@app.command("fetch")
def validator_fetch(
    submission_ids: Optional[list[int]] = typer.Argument(None, help="One or more submission ids."),
    out: Path = typer.Option(..., "--out", help="Empty folder for one submission (the brain's /submission). "
                             "With several ids or --all-pending: a parent folder that gets submission-<id>/ inside."),
    all_pending: bool = typer.Option(False, "--all-pending", help="Fetch every pending submission of --challenge."),
    challenge: Optional[str] = typer.Option(None, "--challenge", help="Challenge for --all-pending."),
    phase: Optional[str] = typer.Option(None, "--phase", help="public or private, for --all-pending."),
    wallet_name: str = typer.Option("validator", "--wallet", help="Bittensor wallet name."),
    wallet_hotkey: str = typer.Option("default", "--hotkey", help="Linked validator hotkey in that wallet."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
    skip_weights: bool = typer.Option(False, "--skip-weights", help="Fetch and check the ZIP only."),
) -> None:
    """Download submissions, check the ZIP, agent.yaml and every weights file against the signed hashes.

    Each request is signed by your linked validator hotkey; no API key is used. The wallet is unlocked once
    per run, so fetch several submissions in one run. Only submissions of an active challenge in its current
    evaluation phase can be fetched, and not ones this hotkey has already evaluated. Every fetch is audited.
    """
    ids = list(submission_ids or [])
    if all_pending:
        if not challenge:
            raise ApiError(400, "--all-pending needs --challenge")
        if ids:
            raise ApiError(400, "pass submission ids or --all-pending, not both")
        params = {"challenge_id": challenge, **({"phase": phase} if phase else {})}
        ids = [s["submission_id"] for s in api().get("/v1/validator/submissions", params=params)["items"]]
        if not ids:
            console.print("Nothing pending.")
            return
    if not ids:
        raise ApiError(400, "pass at least one submission id, or --all-pending --challenge X")
    signer = wallet.hotkey_signer(wallet_name, wallet_hotkey, wallet_path)
    client = api(require_key=False)
    if len(ids) == 1 and not all_pending:
        report(_fetch_one(client, signer, ids[0], out, skip_weights))
        console.print(f"[green]Ready[/green]: {out} matches what the miner signed. Run `brain-comm check {out}` in "
                      "the brain image next.")
        return
    ready: list[int] = []
    skipped: list[str] = []
    failed: list[str] = []
    for sid in dict.fromkeys(ids):
        target = out / f"submission-{sid}"
        console.print(f"[bold]#{sid}[/bold]")
        try:
            problems = _fetch_one(client, signer, sid, target, skip_weights)
        except ApiError as exc:
            (skipped if exc.status == 409 else failed).append(f"#{sid}: {exc.detail}")
            continue
        if problems:
            failed.append(f"#{sid}: " + "; ".join(problems))
        else:
            ready.append(sid)
    console.print(f"[green]Ready[/green]: {len(ready)} in {out}" + (f" ({', '.join(f'#{i}' for i in ready)})" if ready else ""))
    for line in skipped:
        console.print(f"[yellow]skipped[/yellow] {line}")
    for line in failed:
        err.print(f"[red]x[/red] {line}")
    if failed:
        raise typer.Exit(1)