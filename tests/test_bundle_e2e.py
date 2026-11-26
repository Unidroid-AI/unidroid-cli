"""`udcli submission submit --path` against the real backend in-process, with Hugging Face faked by the backend's FakeHub."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("unidroid_backend")
pytest.importorskip("sr25519")

from test_agent import make_submission  # noqa: E402
from test_backend_e2e import ADMIN, api_key, backend, iso, make_signer, run, signup, write_bundle  # noqa: E402, F401
from unidroid_cli import hfrepo, wallet  # noqa: E402


def test_submit_bundle_end_to_end(backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client, hub, set_chain, platform = backend
    admin_signup = signup(client, ADMIN)
    admin = {"Authorization": f"Bearer {admin_signup['token']}"}
    client.patch("/v1/admin/brains/pi0.5-v0", headers=admin,
                 json={"image": "ghcr.io/unidroid/brain-pi0.5-v0@sha256:def"})
    run("auth", "login", "--key", api_key(client, admin_signup["token"]))
    run("bench", "upload", str(write_bundle(tmp_path / "bpub", "b-pub")), "--visibility", "public")
    assert client.post("/v1/admin/benchmarks/b-pub/accept", headers=admin,
                       json={"visibility": "public"}).status_code == 200
    now = datetime.now(UTC)
    names = ["contest_start", "eval_start", "review_start", "reward_start", "reward_end"]
    sched = {n: iso(now - timedelta(minutes=30) + timedelta(hours=i)) for i, n in enumerate(names)}
    r = client.post("/v1/admin/challenges", headers=admin, json={
        "id": "pi05-bundle", "name": "pi0.5 bundle", "brain_id": "pi0.5-v0", "simulation": "isaacsim",
        "task_repo": "https://github.com/unidroid/franka-tabletop",
        "eval_repo": "https://github.com/unidroid/franka-eval", "task_commit": "a" * 40, "eval_commit": "b" * 40, "brain_comm_commit": "c" * 40,
        "sandbox_image": "ghcr.io/unidroid-ai/sandbox-isaaclab@sha256:" + "d" * 64,
        "public_eval": "runtime: brain\nbenchmark_env_id: b-pub\nnum_episodes: 1\nbrain:\n  socket_dir: /run/brain\n",
        "private_eval": "runtime: brain\nbenchmark_env_id: b-pub\nnum_episodes: 2\nbrain:\n  socket_dir: /run/brain\n",
        "public_benchmark_id": "b-pub", "private_benchmark_id": "b-pub",
        "fee_base_rao": 100_000_000, "status": "active", **sched})
    assert r.status_code == 200, r.text

    miner = signup(client, "m@x.test")
    miner_key = api_key(client, miner["token"])
    run("auth", "login", "--key", miner_key)
    hub.tokens["hf_alice_read"] = "alice"
    run("auth", "hf", "set", "--token", "hf_alice_read")
    coldkey, hotkey = make_signer(), make_signer()
    monkeypatch.setattr(wallet, "coldkey_signer", lambda name, path=None: coldkey)
    monkeypatch.setattr(wallet, "hotkey_signer", lambda name, hk, path=None: hotkey)
    run("account", "coldkey", "register", "--wallet", "miner")
    set_chain(transfers=[{"ref": "1-1", "sender": coldkey.ss58, "receiver": platform, "amount_rao": 10**9}],
              registered=[hotkey.ss58])
    run("account", "claim", "1-1")

    # The CLI pushes weights/ with the local write token; the fake Hub stands in for huggingface_hub.
    def fake_resolve(repo, revision, token):
        if repo not in hub.repos:
            raise hfrepo.HfRepoError("not found")
        sha = revision if revision in hub.repos[repo] else list(hub.repos[repo])[-1]
        files = hub.file_manifest(repo, sha, "hf_alice_read")
        return hfrepo.RepoSnapshot(repo, sha, [hfrepo.RepoFile(f.path, f.hash, f.size, f.lfs) for f in files])

    pushes = []

    def fake_push(repo, files, token, *, private=True, message="", on_delete=None):
        pushes.append(repo)
        content = {".gitattributes": b"* filter=lfs\n", **{p: Path(f).read_bytes() for p, f in files.items()}}
        return hub.add_commit(repo, content, private_for={"alice"} if private else None)

    monkeypatch.setattr(hfrepo, "resolve", fake_resolve)
    monkeypatch.setattr(hfrepo, "push_weights", fake_push)
    monkeypatch.setattr(hfrepo, "local_token", lambda explicit=None: "hf_alice_write")
    monkeypatch.setattr(hfrepo, "check_can_push", lambda repo, token, source=None: None)

    root = make_submission(tmp_path / "sub")
    assert "All checks passed" not in run("submission", "check", "--path", str(root), "--offline", ok=False).output
    run("submission", "hash", "--path", str(root))
    assert "All checks passed" in run("submission", "check", "--path", str(root), "--challenge", "pi05-bundle").output

    out = run("submission", "submit", "--path", str(root), "--hf-repo", "alice/pi05-weights", "--challenge", "pi05-bundle",
              "--yes").output
    assert "Submitted" in out and "0.1000 TAO" in out and pushes == ["alice/pi05-weights"]
    subs = json.loads(run("submission", "list", "--json").output)
    assert subs[0]["mode"] == "bundle" and subs[0]["bundle"]["files"] == 3

    # Nothing changed: the second submission reuses the pinned commit instead of pushing again.
    out = run("submission", "submit", "--path", str(root), "--hf-repo", "alice/pi05-weights", "--challenge", "pi05-bundle",
              "--yes").output
    assert "already holds these weights" in out and pushes == ["alice/pi05-weights"]

    # A submit from a folder that is not a submission is refused before anything is signed.
    bad = run("submission", "submit", "--hf-repo", "alice/pi05-weights", "--challenge", "pi05-bundle", "--yes", ok=False)
    assert bad.exit_code != 0

    # A validator fetches the latest submission and every hash is checked on its machine.
    vkey = make_signer()
    validator = signup(client, "v@x.test")
    vid = validator["user"]["id"]
    client.post(f"/v1/admin/users/{vid}/role", headers=admin, json={"role": "validator"})
    set_chain(validators={vkey.ss58: 1000.0})
    assert client.post(f"/v1/admin/users/{vid}/hotkeys", headers=admin, json={"ss58": vkey.ss58}).status_code == 200
    run("auth", "login", "--key", api_key(client, validator["token"]))

    def fake_download(repo, sha, token, dest, *, declared=None):
        assert token == "hf_alice_read"
        for path, data in hub.repos[repo][sha].items():
            if path != ".gitattributes":
                (Path(dest) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(dest) / path).write_bytes(data)

    monkeypatch.setattr(hfrepo, "download", fake_download)
    monkeypatch.setattr(wallet, "hotkey_signer", lambda name, hk, path=None: vkey)
    sid = max(s["id"] for s in json.loads(run("submission", "list", "--json", "--api-key", miner_key).output))
    assert str(sid) in run("validator", "pending", "--challenge", "pi05-bundle").output
    out = run("validator", "fetch", str(sid), "--out", str(tmp_path / "fetched")).output
    assert "Ready" in out
    assert (tmp_path / "fetched" / "brain" / "policy.py").is_file()
    assert sorted(p.name for p in (tmp_path / "fetched" / "weights").rglob("*") if p.is_file()) == sorted(
        p.name for p in (root / "weights").rglob("*") if p.is_file() and not p.name.startswith((".", "._")))

    # Weights changed under the pinned commit: the fetch stops with the file that differs.
    sha = subs[0]["commit_sha"]
    first = sorted(hub.repos["alice/pi05-weights"][sha])[-1]
    hub.repos["alice/pi05-weights"][sha][first] = b"tampered"
    bad = run("validator", "fetch", str(sid), "--out", str(tmp_path / "again"), ok=False)
    assert first in bad.output

    # pending lists by phase for the active challenge; the private phase is not open yet.
    listed = run("validator", "pending", "--challenge", "pi05-bundle", "--phase", "public").output
    assert "public phase until" in listed and str(sid) in listed
    private = json.loads(run("validator", "pending", "--challenge", "pi05-bundle", "--phase", "private", "--json").output)
    assert private["items"] == [] and private["challenges"][0]["current_phase"] == "public"
    assert run("validator", "pending", "--challenge", "pi05-bundle", "--phase", "x", ok=False).exit_code != 0

    # Several ids in one run unlock the wallet once; one failing id does not stop the others.
    loads = []

    def counting_signer(name, hk, path=None):
        loads.append(1)
        return vkey

    monkeypatch.setattr(wallet, "hotkey_signer", counting_signer)
    multi = run("validator", "fetch", str(sid), "999999", "--out", str(tmp_path / "multi"), "--skip-weights", ok=False)
    assert len(loads) == 1 and (tmp_path / "multi" / f"submission-{sid}" / "brain" / "policy.py").is_file()
    assert "Ready" in multi.output and "#999999" in multi.output

    # A hotkey that is not linked to a validator account is refused.
    monkeypatch.setattr(wallet, "hotkey_signer", lambda name, hk, path=None: make_signer())
    refused = run("validator", "fetch", str(sid), "--out", str(tmp_path / "unlinked"), ok=False)
    assert "not linked" in str(refused.exception)
