"""udcli validator: pending submissions and fetching one with every hash checked."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Optional

import typer
from rich.table import Table

from .. import agent, hfrepo, protocol
from .._common import api, console, emit_json, group, hash_progress, local_time, report
from ..http import ApiError

app = group("Validator accounts: pending submissions and fetching one with every hash checked.")


@app.command("pending")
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


@app.command("fetch")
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
                report([f"ZIP sha256 {sha} differs from the signed {b['sha256']}"])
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
            problems += agent.weights_diff(declared, agent.hash_weights(out, hash_progress))
    report(problems)
    console.print(f"[green]Ready[/green]: {out} matches what the miner signed. Run `brain-comm check {out}` in the "
                  "brain image next.")
