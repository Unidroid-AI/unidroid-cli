"""udcli against the real backend app in-process. Skipped unless unidroid-backend is installed."""

from __future__ import annotations

import json
import os
import secrets
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

pytest.importorskip("unidroid_backend")
sr25519 = pytest.importorskip("sr25519")

from fastapi.testclient import TestClient  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

from test_agent import make_submission  # noqa: E402
from udbench import BundleError  # noqa: E402
from unidroid_cli import cli, hfrepo, http, wallet  # noqa: E402

ADMIN = "admin@unidroid.test"


def make_signer(seed: bytes | None = None) -> wallet.Signer:
    from unidroid_backend.protocol import ss58_encode

    pair = sr25519.pair_from_seed(seed or secrets.token_bytes(32))
    return wallet.Signer(ss58_encode(pair[0]), lambda msg: sr25519.sign(pair, msg).hex())


class _BufferedTransport(httpx.BaseTransport):
    """Starlette's test transport returns a response stream httpx.Client does not accept; buffer it."""

    def __init__(self, inner: httpx.BaseTransport):
        self.inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self.inner.handle_request(request)
        return httpx.Response(resp.status_code, headers=resp.headers, content=resp.read(), request=request)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    chain_file = tmp_path / "chain.yaml"
    chain_file.write_text(yaml.safe_dump({"registered": [], "validators": {}, "transfers": []}))
    platform = make_signer(b"\x09" * 32).ss58
    for k, v in {
        "UNIDROID_DATABASE_URL": f"sqlite:///{tmp_path / 'db.sqlite'}", "UNIDROID_HF_BACKEND": "fake",
        "UNIDROID_EMAIL_BACKEND": "console", "UNIDROID_CHAIN_BACKEND": "dev",
        "UNIDROID_DEV_CHAIN_FILE": str(chain_file),
        "UNIDROID_LOCAL_STORAGE_DIR": str(tmp_path / "storage"),
        "UNIDROID_LOCAL_SUBMISSIONS_DIR": str(tmp_path / "submissions"),
        "UNIDROID_ENVHUB_BACKEND": "fake", "UNIDROID_ENVHUB_FAKE_DIR": str(tmp_path / "envhub"),
        "UNIDROID_PUBLISH_WORK_DIR": str(tmp_path / "publish"), "UNIDROID_PUBLIC_URL": "http://testserver",
        "UNIDROID_BOOTSTRAP_ADMIN_EMAIL": ADMIN, "UNIDROID_PLATFORM_ADDRESS": platform,
        "UNIDROID_API_URL": "http://testserver", "UNIDROID_HOME": str(tmp_path / "home"),
        "UNIDROID_FERNET_KEY": "",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("UNIDROID_API_KEY", raising=False)
    from unidroid_backend import config, db, security
    from unidroid_backend.main import create_app
    from unidroid_backend.services import chain, envhub, hf, storage

    for fn in (config.get_settings, db.get_engine, db.get_sessionmaker, security._fernet, chain.get_chain,
               hf.get_hf, storage.get_storage, storage.get_submission_storage, envhub.get_envhub):
        fn.cache_clear()
    with TestClient(create_app()) as client:
        monkeypatch.setattr(http, "TRANSPORT", _BufferedTransport(client._transport))
        monkeypatch.setattr(cli.console, "width", 300)
        monkeypatch.setattr(cli.err, "width", 300)

        def set_chain(**data):
            current = yaml.safe_load(chain_file.read_text()) or {}
            current.update(data)
            chain_file.write_text(yaml.safe_dump(current))
            os.utime(chain_file, (time.time() + 1, time.time() + 1))

        yield client, hf.get_hf(), set_chain, platform


def run(*args: str, ok: bool = True):
    result = CliRunner().invoke(cli.app, list(args))
    if ok:
        assert result.exit_code == 0, f"{args}: {result.output}\n{result.exception!r}"
    return result


def signup(client, email: str) -> dict:
    from unidroid_backend.services.email import latest_signup_code

    r = client.post("/v1/auth/signup", json={"email": email, "password": "password123"})
    assert r.status_code == 202, r.text
    r = client.post("/v1/auth/signup/verify", json={"email": email, "code": latest_signup_code(email)})
    assert r.status_code == 200, r.text
    return r.json()


def credit_usd(user_id: int, micros: int, ref: str) -> None:
    """Test funds straight through the ledger, in micro-dollars (a real deposit needs the chain watcher)."""
    from unidroid_backend.db import get_sessionmaker
    from unidroid_backend.services import ledger

    with get_sessionmaker()() as db:
        ledger.credit_user(db, user_id, micros, kind="adjustment", ref=ref, note="test")
        db.commit()


def api_key(client, session: str) -> str:
    r = client.post("/v1/account/api-keys", headers={"Authorization": f"Bearer {session}"},
                    json={"name": "cli"})
    return r.json()["key"]


def write_bundle(folder: Path, bench_id: str, fmt: str = "libero") -> Path:
    (folder / "scenes").mkdir(parents=True)
    (folder / "scenes" / "a.json").write_text("{}")
    (folder / "manifest.yaml").write_text(yaml.safe_dump({
        "id": bench_id, "name": bench_id, "category": "manipulation",
        "format": fmt, "description": "test",
        "robot": "franka-panda", "robot_type": "arm"}))
    return folder


def test_cli_end_to_end(backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client, hub, set_chain, platform = backend
    admin_signup = signup(client, ADMIN)
    admin = {"Authorization": f"Bearer {admin_signup['token']}"}

    # Team uploads two bundles through the CLI; admin accepts.
    team = signup(client, "team@x.test")
    client.post(f"/v1/admin/users/{team['user']['id']}/role", headers=admin, json={"role": "team"})
    run("auth", "login", "--key", api_key(client, team["token"]))
    out = run("bench", "upload", str(write_bundle(tmp_path / "pub", "libero-public")), "--visibility", "public")
    assert "pending_review" in out.output
    run("bench", "upload", str(write_bundle(tmp_path / "hid", "libero-hidden")), "--visibility", "private")
    assert "libero-hidden" in run("bench", "status").output
    r = client.post("/v1/admin/benchmarks/libero-public/accept", headers=admin,
                    json={"visibility": "public"})
    assert r.json()["state"] == "public_live"

    # An admin links an EnvHub environment; the bundle stays on (fake) EnvHub.
    from unidroid_backend.services.envhub import get_envhub

    bundle = tmp_path / "ft.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("manifest.yaml", "id: franka-tabletop-v13\nname: Franka tabletop\n"
                    "category: manipulation\nformat: isaac-eval\ndescription: EnvHub scenes\nversion: '13'\n")
        zf.writestr("benchmark.yaml", "tasks: []\n")
    get_envhub().add("franka-tabletop-v13", bundle.read_bytes())
    run("auth", "login", "--key", api_key(client, admin_signup["token"]))
    out = run("bench", "link", "franka-tabletop-v13", "--visibility", "public")
    assert "Linked franka-tabletop-v13 -> EnvHub franka-tabletop-v13: pending_review" in out.output
    assert "EnvHub" in run("bench", "status").output
    r = client.post("/v1/admin/benchmarks/franka-tabletop-v13/accept", headers=admin,
                    json={"visibility": "public"})
    assert r.json()["state"] == "public_live"

    # An isaac-eval bundle hosted on Unidroid, laid out like an EnvHub environment but not on EnvHub. The CLI
    # refuses it before sending anything while benchmark.yaml is missing; the server accepts the complete one.
    hosted = write_bundle(tmp_path / "ft-hosted", "franka-hosted", fmt="isaac-eval")
    (hosted / ".env").write_text("HF_TOKEN=secret")
    refused = run("bench", "upload", str(hosted), "--visibility", "public", ok=False)
    assert isinstance(refused.exception, BundleError) and "benchmark.yaml" in str(refused.exception)
    assert "franka-hosted" not in run("bench", "status").output
    (hosted / "benchmark.yaml").write_text("tasks: []\n")
    assert "ok franka-hosted" in run("bench", "check", str(hosted)).output
    sent = run("bench", "upload", str(hosted), "--visibility", "public").output
    assert "pending_review" in sent and "Left out: .env" in sent
    r = client.post("/v1/admin/benchmarks/franka-hosted/accept", headers=admin, json={"visibility": "public"})
    assert r.json()["state"] == "public_live" and r.json()["source"]["kind"] == "hosted"

    now = datetime.now(UTC)
    names = ["contest_start", "eval_start", "review_start", "reward_start", "reward_end"]
    sched = {n: iso(now - timedelta(minutes=30) + timedelta(hours=i)) for i, n in enumerate(names)}
    public_eval = (
        "runtime: brain\n"
        "benchmark_env_id: libero-public\n"
        "num_episodes: 10\n"
        "seeds: [1]\n"
        "brain:\n"
        "  socket_dir: /run/brain\n"
    )
    private_eval = (
        "runtime: brain\n"
        "benchmark_env_id: libero-hidden\n"
        "num_episodes: 50\n"
        "seeds: [5]\n"
        "brain:\n"
        "  socket_dir: /run/brain\n"
    )
    r = client.post("/v1/admin/challenges", headers=admin, json={
        "id": "pi05-s1", "name": "pi0.5 S1", "brain_id": "pi0.5-v0", "simulation": "isaacsim",
        "task_repo": "https://github.com/unidroid/franka-tabletop",
        "eval_repo": "https://github.com/unidroid/franka-eval",
        "task_commit": "a" * 40, "eval_commit": "b" * 40,        "sandbox_image": "ghcr.io/unidroid-ai/sandbox-isaaclab@sha256:" + "d" * 64,
        "public_eval": public_eval, "private_eval": private_eval,
        "fee_base": 100_000, "fee_max": 500_000, "status": "active",  # $0.10 and $0.50 in micro-dollars
        "public_benchmark_id": "libero-public", "private_benchmark_id": "libero-hidden", **sched})
    assert r.status_code == 200, r.text
    client.post("/v1/admin/benchmarks/libero-hidden/accept", headers=admin,
                json={"visibility": "private", "challenge_id": "pi05-s1"})

    # Miner: login, HF token, funds.
    miner = signup(client, "m@x.test")
    run("auth", "login", "--key", api_key(client, miner["token"]))
    assert "m@x.test" in run("auth", "whoami").output
    hub.tokens["hf_alice_readtoken"] = "alice"
    assert "alice" in run("auth", "hf", "set", "--token", "hf_alice_readtoken").output
    hotkey = make_signer()
    monkeypatch.setattr(wallet, "hotkey_signer", lambda name, hk, path=None: hotkey)
    set_chain(registered=[hotkey.ss58])
    credit_usd(miner["user"]["id"], 1_000_000, "test-funds:miner")
    assert "$1.00" in run("account", "balance").output

    # Submission folder: hash weights, check, push to (fake) Hugging Face, upload the bundle.
    root = make_submission(tmp_path / "sub")
    run("submission", "hash", "--path", str(root))

    def fake_resolve(repo, revision, token):
        if repo not in hub.repos:
            raise hfrepo.HfRepoError("not found")
        sha = revision if revision in hub.repos[repo] else list(hub.repos[repo])[-1]
        files = hub.file_manifest(repo, sha, "hf_alice_readtoken")
        return hfrepo.RepoSnapshot(repo, sha, [hfrepo.RepoFile(f.path, f.hash, f.size, f.lfs) for f in files])

    def fake_push(repo, files, token, *, private=True, message="", on_delete=None):
        content = {".gitattributes": b"* filter=lfs\n", **{p: Path(f).read_bytes() for p, f in files.items()}}
        return hub.add_commit(repo, content, private_for={"alice"} if private else None)

    monkeypatch.setattr(hfrepo, "resolve", fake_resolve)
    monkeypatch.setattr(hfrepo, "push_weights", fake_push)
    monkeypatch.setattr(hfrepo, "local_token", lambda explicit=None: "local")
    monkeypatch.setattr(hfrepo, "check_can_push", lambda repo, token, source=None: None)
    listing = run("challenge", "list").output
    assert "pi05-s1" in listing and "(VLA)" in listing
    row = json.loads(run("challenge", "list", "--json").output)[0]
    assert row["brain"]["id"] == "pi0.5-v0" and row["robots"] == [{"robot": "franka-panda", "robot_type": "arm"}]
    shown = run("challenge", "show", "pi05-s1").output
    assert "private: libero-hidden" in shown and "pi0.5-v0" in shown
    assert "private eval  YAML (6 lines)" in shown and "seeds: [5]" not in shown
    assert "github.com/unidroid/franka-tabletop" in shown
    assert "All checks passed" in run("submission", "check", "--path", str(root), "--challenge", "pi05-s1").output
    out = run("submission", "submit", "--path", str(root), "--hf-repo", "alice/pi05", "--yes")
    assert "Submitted" in out.output and "$0.10" in out.output
    assert "accepted" in run("submission", "list").output
    assert "$0.90" in run("account", "balance").output
    ledger = run("account", "ledger").output
    assert "-$0.10" in ledger and "$0.90" in ledger
    sub_id = json.loads(run("submission", "list", "--json").output)[0]["id"]
    shown = run("submission", "show", str(sub_id)).output
    assert "[counted]" in shown and "public evaluation, running: score -" in shown

    # A replayed / closed-window submission surfaces the server's reason.
    bad = run("submission", "submit", "--path", str(root), "--hf-repo", "alice/pi05", "--challenge", "nope",
              "--yes", ok=False)
    assert isinstance(bad.exception, http.ApiError) and bad.exception.status == 404

    # BenchHub downloads: public ok (cached, sha-verified), private refused with the rule's reason.
    run("bench", "download", "libero-public")
    assert (tmp_path / "home" / "bench-cache" / "libero-public" / "bundle" / "manifest.yaml").is_file()
    run("bench", "download", "libero-public")  # served from cache
    assert "libero-public" in run("bench", "cache", "list").output
    denied = run("bench", "download", "libero-hidden", ok=False)
    assert "validators/team only" in denied.exception.detail
    assert "cannot download" in run("bench", "info", "libero-hidden").output

    # EnvHub-linked bundles download the same way, through the API, with no EnvHub key on this machine.
    run("bench", "download", "franka-tabletop-v13")
    cached = tmp_path / "home" / "bench-cache" / "franka-tabletop-v13"
    assert (cached / "bundle" / "benchmark.yaml").is_file()
    assert json.loads((cached / "meta.json").read_text())["source"] == "envhub"
    assert "source: EnvHub franka-tabletop-v13" in run("bench", "info", "franka-tabletop-v13").output
    listed = {b["id"]: b["source"] for b in json.loads(run("bench", "list", "--json").output)}
    assert listed["franka-tabletop-v13"] == {"kind": "envhub", "envhub_env_id": "franka-tabletop-v13"}
    assert listed["libero-public"]["kind"] == "hosted"

    # The hosted isaac-eval bundle arrives exactly as the EnvHub one does: the same files, no EnvHub involved.
    run("bench", "download", "franka-hosted")
    cached = tmp_path / "home" / "bench-cache" / "franka-hosted"
    assert (cached / "bundle" / "benchmark.yaml").is_file() and (cached / "bundle" / "manifest.yaml").is_file()
    assert not (cached / "bundle" / ".env").exists()
    assert json.loads((cached / "meta.json").read_text())["source"] == "hosted"
    assert "ok franka-hosted" in run("bench", "verify", "franka-hosted").output
    assert listed["franka-hosted"] == {"kind": "hosted", "envhub_env_id": None}
