"""udcli submission: prepare, check, evaluate, submit and track your entries."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

import typer
from rich.table import Table

from .. import agent, bench, checks, compare, config, hfrepo, protocol, uploads, wallet
from .._common import api, console, emit_json, err, group, hash_progress, local_time, pick_challenge, report, tao
from ..http import Api, ApiError

app = group("Your entries, in order: hash, push, check, eval, submit, then list and show.")


# ------------------------------------------------------------------ prepare a submission folder

def _check_submission_folder(path: Path, *, hash_weights: bool = True) -> agent.Report:
    report_ = agent.check(path, hash_weights_too=hash_weights, progress=hash_progress)
    for name in report_.skipped:
        console.print(f"[yellow]not in the bundle:[/yellow] {name}", highlight=False)
    if report_.bundle:
        size = sum(p.stat().st_size for _, p in report_.bundle)
        weights = sum(w.size for w in report_.local.values())
        console.print(f"Bundle: {len(report_.bundle)} files, {size / 1e6:.2f} MB. Weights: {len(report_.local)} files, "
                      f"{weights / 1e9:.2f} GB.")
    return report_


@app.command("hash")
def submission_hash(
    path: Path = typer.Option(Path("."), "--path", help="The submission folder (agent.yaml, brain/, weights/)."),
    check_only: bool = typer.Option(False, "--check", help="Only compare; exit 1 when agent.yaml is out of date."),
) -> None:
    """Hash every file in weights/ and write the sha256 map into agent.yaml's `weights:` block.

    Only that block is rewritten (sorted by path); every other line and comment stays as it is.
    """
    text, cfg = agent.read_agent(path)
    local = agent.hash_weights(path, hash_progress)
    declared = agent.declared_weights(cfg)
    diff = agent.weights_diff(declared, local)
    if check_only:
        report(diff)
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


@app.command("push")
def submission_push(
    path: Path = typer.Option(Path("."), "--path", help="Submission folder; its weights/ is pushed."),
    hf_repo: str = typer.Option(..., "--hf-repo", help="owner/name on Hugging Face (created private if missing)."),
    hf_token: Optional[str] = typer.Option(None, "--hf-token", envvar="HF_TOKEN",
                                           help="Write token (defaults to `hf auth login`). Stays on this machine."),
    public_repo: bool = typer.Option(False, "--public-repo"),
) -> None:
    """Push weights/ to Hugging Face so the repo holds exactly the files hashed in agent.yaml."""
    _, cfg = agent.read_agent(path)
    local = agent.hash_weights(path, hash_progress)
    diff = agent.weights_diff(agent.declared_weights(cfg), local)
    if diff:
        report(diff + ["run `udcli submission hash` first"])
    token = hfrepo.local_token(hf_token)
    if not token:
        raise ApiError(401, "pass --hf-token, set HF_TOKEN or run `hf auth login`")
    sha = hfrepo.push_weights(hf_repo, {p: path / agent.WEIGHTS_DIR / p for p in local}, token,
                              private=not public_repo)
    console.print(f"[green]Pushed[/green] {len(local)} files to {hf_repo} at commit {sha}.")


@app.command("check")
def submission_check(
    path: Path = typer.Option(Path("."), "--path", help="brain-comm submission folder (agent.yaml, brain/, weights/)."),
    challenge: Optional[str] = typer.Option(None, "--challenge", help="Also confirm this challenge is open."),
    offline: bool = typer.Option(False, "--offline", help="Skip the challenge lookup."),
) -> None:
    """Check a submission folder: layout, schema, weight hashes and the bundle rules."""
    if challenge and not offline:
        ch = pick_challenge(api(require_key=False), challenge)
        if not ch["accepting_submissions"]:
            if ch.get("test_mode") and ch["current_period"] == "contest":
                raise ApiError(403, f"{ch['id']} is in test mode; only whitelisted accounts can submit")
            raise ApiError(409, f"{ch['id']} is in its {ch['current_period']} period; uploads are closed")
    report(_check_submission_folder(path).problems)


# ------------------------------------------------------------------ local evaluation

def docker_command(image: str, model: Path, benches: dict[str, Path], out: Path, cfg: Path, gpus: str) -> list[str]:
    """Same sandbox as the validator."""
    cmd = ["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--read-only", "--tmpfs", "/tmp:rw,exec,size=16g", "--shm-size", "8g", "-e", "HOME=/tmp"]
    mounts = [f"{model.resolve()}:/model:ro", f"{out.resolve()}:/out", f"{cfg.resolve()}:/config:ro",
              *(f"{path.resolve()}:/benchmark/{bench_id}:ro" for bench_id, path in benches.items())]
    for m in mounts:
        cmd += ["-v", m]
    if gpus:
        cmd += ["--gpus", gpus]
    return cmd + [image]


@app.command("eval")
def submission_eval(
    challenge: Optional[str] = typer.Option(None, "--challenge"),
    model_dir: Optional[Path] = typer.Option(
        None, "--model-dir", help="Local model folder, mounted at /model (not the submission folder)."),
    path: Optional[Path] = typer.Option(None, "--path", hidden=True, help="Old name of --model-dir."),
    hf_repo: Optional[str] = typer.Option(None, "--hf-repo"),
    revision: str = typer.Option("main", "--revision"),
    hf_token: Optional[str] = typer.Option(None, "--hf-token", envvar="HF_TOKEN"),
    image: Optional[str] = typer.Option(None, "--image", help="Evaluator container image."),
    gpus: str = typer.Option("all", "--gpus", help="Docker --gpus value; empty for CPU."),
    out_dir: Optional[Path] = typer.Option(None, "--out"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the docker command only."),
) -> None:
    """Evaluate a model locally: run an evaluator image with the challenge's public eval config.

    Linked public benchmarks are mounted for the image, in the same sandbox as validators.
    """
    client = api()
    ch = pick_challenge(client, challenge)
    public_eval = ch.get("public_eval") or ""
    if not isinstance(public_eval, str) or not public_eval.strip():
        raise ApiError(400, f"{ch['id']} has no public evaluation to run locally")
    pub_bench = (ch.get("benchmarks") or {}).get("public")
    public = [pub_bench] if pub_bench and pub_bench.get("visibility") == "public" else []
    if not image:
        pinned = (ch.get("pins") or {}).get("sandbox_image")
        hint = (f" (the challenge's pinned sandbox image is {pinned}, but it needs the task, eval and brain-comm "
                "checkouts mounted as validators do, so pass an evaluator image that runs standalone)") if pinned else ""
        raise ApiError(400, "pass --image with an evaluator container image" + hint)
    benches = {b["id"]: bench.download(client, b["id"],
                                                 config.bench_cache_dir()) for b in public}
    if path and not model_dir:
        err.print("[yellow]--path is now --model-dir for `submission eval`; the old name will be removed.[/yellow]")
        model_dir = path
    if model_dir:
        model = model_dir
    elif hf_repo:
        from huggingface_hub import snapshot_download

        token = hfrepo.local_token(hf_token)
        snap = hfrepo.resolve(hf_repo, revision, token)
        model = config.home() / "models" / hf_repo.replace("/", "__") / snap.commit_sha
        snapshot_download(hf_repo, revision=snap.commit_sha, token=token or False, local_dir=model)
    else:
        raise ApiError(400, "pass --model-dir or --hf-repo")
    out = out_dir or Path(f"udcli-eval-{ch['id']}-{int(time.time())}")
    cfg = out / "config"
    (out / "out").mkdir(parents=True, exist_ok=True)
    cfg.mkdir(parents=True, exist_ok=True)
    # Bytes, not text: the config sha256 must match the platform's on Windows too.
    (cfg / "eval.yaml").write_bytes(public_eval.encode("utf-8"))
    cmd = docker_command(image, model, benches, out / "out", cfg, gpus)
    typer.echo(subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd))
    if dry_run:
        return
    if not shutil.which("docker"):
        raise ApiError(400, "docker is not installed or not on PATH")
    code = subprocess.call(cmd)
    results_path = out / "out" / "results.json"
    if code != 0 or not results_path.is_file():
        raise ApiError(1, f"evaluator failed (exit code {code}); see the output above")
    results = json.loads(results_path.read_text(encoding="utf-8"))
    console.print(f"[green]Score {results.get('score')}[/green]  metrics={results.get('metrics')}  ({results_path})")
    console.print(f"Compare with validators: udcli submission show <submission-id> --compare {results_path}",
                  markup=False)


# ------------------------------------------------------------------ submit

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
        if ch.get("test_mode") and ch["current_period"] == "contest":
            raise ApiError(403, f"{ch['id']} is in test mode; only whitelisted accounts can submit")
        raise ApiError(409, f"{ch['id']} is in its {ch['current_period']} period; uploads are closed")
    return ch


@app.command("submit")
def submission_submit(
    hf_repo: str = typer.Option(..., "--hf-repo", help="owner/name on Hugging Face for weights/."),
    path: Path = typer.Option(Path("."), "--path", help="brain-comm submission folder (agent.yaml, brain/, train/, weights/). "
                                                       "weights/ goes to --hf-repo; the rest is uploaded to Unidroid as a hashed ZIP."),
    revision: str = typer.Option("main", "--revision",
                                 help="Branch, tag or commit; pinned to a commit SHA. Anything other than main "
                                      "needs --skip-upload: a normal submit always pushes to main."),
    challenge: Optional[str] = typer.Option(None, "--challenge"),
    skip_upload: bool = typer.Option(False, "--skip-upload",
                                     help="weights/ is already at --revision; do not push it."),
    write_hashes: bool = typer.Option(False, "--write-hashes",
                                      help="Update agent.yaml's weights hashes without asking."),
    public_repo: bool = typer.Option(False, "--public-repo", help="Create --hf-repo as public (default private)."),
    wallet_name: str = typer.Option("miner", "--wallet", help="Bittensor wallet name."),
    wallet_hotkey: str = typer.Option("default", "--hotkey", help="Hotkey name in that wallet."),
    wallet_path: Optional[str] = typer.Option(None, "--wallet-path"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Accept the publication terms without prompting."),
) -> None:
    """Submit a brain-comm folder: hash weights/ into agent.yaml, push weights/ to --hf-repo, pin the
    commit, check it against agent.yaml, then upload the rest as a deterministic ZIP.

    Pushing uses `hf auth login` / HF_TOKEN locally (never sent). Validators use the token from `udcli auth hf set`.
    """
    if revision != "main" and not skip_upload:
        raise ApiError(400, f"--revision {revision} is only used with --skip-upload; without it, weights/ is "
                            "pushed to main and that commit is submitted")
    signer = wallet.hotkey_signer(wallet_name, wallet_hotkey, wallet_path)
    console.print(f"Signing with [bold]--wallet {wallet_name} --hotkey {wallet_hotkey}[/bold] ({signer.ss58})")
    client = api()
    ch = _open_challenge(client, challenge)
    _submit_bundle(client, ch, path, hf_repo, revision, skip_upload=skip_upload,
                   write_hashes=write_hashes, private=not public_repo, signer=signer, yes=yes)


def _uploads_dir() -> Path:
    path = config.home() / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _refresh_hashes(path: Path, write: bool) -> agent.Report:
    report_ = _check_submission_folder(path)
    local = report_.local
    stale = agent.weights_diff(agent.declared_weights(report_.config), local) if local else []
    missing_map = [p for p in report_.problems if p.startswith("weights must be a mapping")]
    others = [p for p in report_.problems if p not in stale and p not in missing_map]
    if others:
        report(others)
    if stale or missing_map:
        for line in stale:
            console.print(f"  {line}", markup=False)
        if not write and not typer.confirm("agent.yaml weights hashes are out of date. Rewrite them?"):
            raise typer.Exit(1)
        new_text = agent.rewrite_weights_block(report_.agent_text, {p: w.sha256 for p, w in local.items()})
        (path / agent.AGENT_YAML).write_bytes(new_text.encode("utf-8"))
        console.print(f"[green]Updated[/green] the weights hashes in {path / agent.AGENT_YAML}.")
        report_ = agent.check(path, hash_weights_too=False)
        report_.local = local
        report(report_.problems + agent.weights_diff(agent.declared_weights(report_.config), local))
    return report_


def _upload_parts(info: dict, archive: Path, state_file: Path) -> list[dict]:
    """Upload the parts, retrying each one. Finished parts are saved in ``state_file``, so a resume skips them."""
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
    stored = {int(n): etag for n, etag in (state.get("parts") or {}).items()}

    def save(part: dict) -> None:
        state.setdefault("parts", {})[str(part["part_number"])] = part["etag"]
        state_file.write_text(json.dumps(state), encoding="utf-8")

    try:
        return uploads.upload_parts(
            archive, info["part_size"], {p["part_number"]: p["url"] for p in info["parts"]},
            stored={n: e for n, e in stored.items() if n in {p["part_number"] for p in info["parts"]}},
            on_part=save, progress=lambda done, total: console.print(f"  uploaded part {done}/{total}"))
    except uploads.PartUploadError as exc:
        raise ApiError(0, f"{exc}; resume with `udcli submission resume {info['upload_id']}`") from None


def _finish_upload(client: Api, info: dict, archive: Path, state_file: Path) -> dict:
    parts = _upload_parts(info, archive, state_file)
    result = client.post(f"/v1/submissions/bundles/{info['upload_id']}/complete", json={"parts": parts})
    state_file.unlink(missing_ok=True)
    archive.unlink(missing_ok=True)
    console.print(f"[green]Submitted[/green] #{result['id']} to {result['challenge_id']} as {result['hotkey']}; "
                  f"fee {tao(result['fee_rao'])}. Bundle sha256 {result['bundle']['sha256']}. Keep "
                  f"{result['hf_repo']}@{result['commit_sha'][:10]} available and unchanged until Review is done.")
    return result


def _announce_deletes(paths: list[str]) -> None:
    console.print(f"[yellow]Removing {len(paths)} file(s) from main that agent.yaml does not declare:[/yellow]")
    for p in paths[:20]:
        console.print(f"  {p}", markup=False)
    if len(paths) > 20:
        console.print(f"  ... and {len(paths) - 20} more")


def _submit_bundle(client: Api, ch: dict, path: Path, hf_repo: str, revision: str, *, skip_upload: bool,
                   write_hashes: bool, private: bool, signer: wallet.Signer, yes: bool) -> None:
    report_ = _refresh_hashes(path, write_hashes)
    declared = agent.declared_weights(report_.config)
    token = hfrepo.local_token()
    # Terms and fee come first: nothing is pushed to Hugging Face until the miner has agreed.
    _terms_and_fee(client, ch, yes)

    if skip_upload:
        snap = hfrepo.resolve(hf_repo, revision, token)
    else:
        if not token:
            raise ApiError(401, "a Hugging Face write token is needed to push weights/: set HF_TOKEN or "
                                "run `hf auth login` (or push yourself and use --skip-upload)")
        try:
            current = hfrepo.resolve(hf_repo, "main", token)
        except hfrepo.HfRepoError:
            current = None
        if current is not None and not hfrepo.weights_problems(current.files, declared, report_.local):
            console.print(f"{hf_repo} main already holds these weights; not pushing.")
            sha = current.commit_sha
        else:
            size = sum(w.size for w in report_.local.values()) / 1e9
            console.print(f"Pushing {len(report_.local)} weights files ({size:.2f} GB) to {hf_repo} "
                          f"({'private' if private else 'public'})...")
            files = {p: path / agent.WEIGHTS_DIR / p for p in report_.local}
            sha = hfrepo.push_weights(hf_repo, files, token, private=private, on_delete=_announce_deletes)
        snap = hfrepo.resolve(hf_repo, sha, token)
    console.print(f"Pinned {hf_repo} -> commit [bold]{snap.commit_sha}[/bold] "
                  f"({len(snap.files)} files, {snap.total_bytes / 1e9:.2f} GB)")
    report(hfrepo.weights_problems(snap.files, declared, report_.local)
           + checks.check([(f.path, f.size) for f in snap.files], checks.challenge_rules(ch)))

    agent_yaml = (path / agent.AGENT_YAML).read_bytes()
    archive = _uploads_dir() / f"bundle-{int(time.time())}-{secrets.token_hex(4)}.zip"
    bundle_sha, bundle_size = agent.write_bundle(report_.bundle, archive)
    console.print(f"Bundle: {len(report_.bundle)} files, {bundle_size / 1e6:.2f} MB, sha256 {bundle_sha}")

    payload = protocol.bundle_submission_payload(
        challenge_id=ch["id"], hotkey=signer.ss58, hf_repo=hf_repo, commit_sha=snap.commit_sha,
        manifest_hash=snap.manifest_hash, bundle_sha256=bundle_sha, bundle_size=bundle_size,
        agent_yaml_sha256=hashlib.sha256(agent_yaml).hexdigest(), weights_digest=protocol.weights_digest(declared),
        nonce=secrets.token_hex(16), timestamp=int(time.time()))
    body = {"payload": payload, "signature": signer.sign(protocol.canonical_json(payload)),
            "agent_yaml": agent_yaml.decode("utf-8")}
    info = client.post("/v1/submissions/bundles", json=body)
    state_file = _uploads_dir() / f"{info['upload_id']}.json"
    state_file.write_text(json.dumps({"upload_id": info["upload_id"], "archive": str(archive),
                                      "challenge_id": ch["id"]}), encoding="utf-8")
    console.print(f"Upload {info['upload_id']} started; checks passed. Uploading the bundle...")
    _finish_upload(client, info, archive, state_file)


@app.command("resume")
def submission_resume(upload_id: str) -> None:
    """Finish an interrupted `udcli submission submit` upload (within 24 hours of starting it)."""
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


# ------------------------------------------------------------------ list / show

def _summary_text(e: Optional[dict]) -> str:
    if not e:
        return "-"
    if e["state"] != "counted":
        return e["state"]
    text = f"#{e['rank']} {e['score']:.4f} ({e['phase']})" if e["score"] is not None else f"waiting ({e['phase']})"
    return text + (f", {e['problems']} failed" if e["problems"] else "")


@app.command("list")
def submission_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """Your submissions. `udcli submission show <id>` shows every validator's result."""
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


@app.command("show")
def submission_show(
    submission_id: int,
    compare_path: Optional[Path] = typer.Option(
        None, "--compare", help="results.json from `udcli submission eval` (<run>/out/results.json) to compare."),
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
