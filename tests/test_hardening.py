"""Release hardening: default URL, submit ordering, shared uploader, safe extraction, credentials, confirmations."""

from __future__ import annotations

import json
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import typer
from typer.testing import CliRunner

from unidroid_cli import cli, config, hfrepo, http, uploads
from unidroid_cli.commands import submission
from unidroid_cli.safe_extract import UnsafeArchive, safe_extract


def test_default_api_url_is_production(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    monkeypatch.delenv("UNIDROID_API_URL", raising=False)
    assert config.api_url() == "https://api.unidroid.ai"


# ------------------------------------------------------------------ submit

def test_revision_needs_skip_upload():
    result = CliRunner().invoke(cli.app, ["submission", "submit", "--hf-repo", "a/b", "--revision", "dev"])
    assert result.exit_code != 0
    assert "--skip-upload" in str(result.exception)


def test_declined_terms_push_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    stub = SimpleNamespace(config={}, local={}, bundle=[], agent_text="")
    monkeypatch.setattr(submission, "_refresh_hashes", lambda path, write: stub)
    monkeypatch.setattr(hfrepo, "local_token", lambda explicit=None: "hf_token")
    monkeypatch.setattr(hfrepo, "check_can_push", lambda repo, token, source=None: None)  # whoami only; no push, no listing

    def declined(client, ch, yes):
        raise typer.Exit(1)

    def forbidden(*args, **kwargs):
        raise AssertionError("Hugging Face was touched before the terms were accepted")

    monkeypatch.setattr(submission, "_terms_and_fee", declined)
    monkeypatch.setattr(hfrepo, "push_weights", forbidden)
    monkeypatch.setattr(hfrepo, "resolve", forbidden)
    with pytest.raises(typer.Exit):
        submission._submit_bundle(None, {"id": "c"}, tmp_path, "a/b", "main", skip_upload=False,
                                  write_hashes=False, private=True, signer=None, yes=False)


def test_push_weights_announces_files_it_will_delete(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    class FakeApi:
        def __init__(self, token=None):
            pass

        def create_repo(self, *args, **kwargs):
            pass

        def create_commit(self, repo, operations, commit_message):
            self.ops = operations
            return SimpleNamespace(oid="c" * 40)

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    monkeypatch.setattr(hfrepo, "resolve", lambda repo, rev, token: SimpleNamespace(
        files=[SimpleNamespace(path=p) for p in ("keep.bin", "old.bin", ".gitattributes", "README.md")]))
    keep = tmp_path / "keep.bin"
    keep.write_bytes(b"x")
    announced: list[list[str]] = []
    sha = hfrepo.push_weights("a/b", {"keep.bin": keep}, "tok", on_delete=announced.append)
    assert sha == "c" * 40
    assert announced == [["old.bin"]]


# ------------------------------------------------------------------ uploader

def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_upload_parts_retries_and_refreshes_expired_urls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(uploads.time, "sleep", lambda s: None)
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaabbbbcc")
    seen: list[tuple[str, bytes]] = []
    failures = {"u1": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append((url, request.content))
        if url.endswith("/old") :
            return httpx.Response(403)
        if failures.get(url.rsplit("/", 1)[-1], 0):
            failures["u1"] -= 1
            return httpx.Response(500)
        return httpx.Response(200, headers={"ETag": f'"etag-{request.content.decode()}"'})

    monkeypatch.setattr(uploads, "raw_client", lambda: _client(handler))
    done: list[dict] = []
    parts = uploads.upload_parts(
        archive, 4, {1: "https://s.test/u1", 2: "https://s.test/old", 3: "https://s.test/u3"},
        refresh=lambda n: "https://s.test/new", jobs=1, on_part=done.append)
    assert parts == [{"part_number": 1, "etag": "etag-aaaa"}, {"part_number": 2, "etag": "etag-bbbb"},
                     {"part_number": 3, "etag": "etag-cc"}]
    assert len(done) == 3 and ("https://s.test/new", b"bbbb") in seen


def test_upload_parts_skips_stored_parts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaabbbb")
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, headers={"ETag": '"new"'})

    monkeypatch.setattr(uploads, "raw_client", lambda: _client(handler))
    parts = uploads.upload_parts(archive, 4, {1: "https://s.test/1", 2: "https://s.test/2"}, stored={1: "kept"})
    assert sent == [b"bbbb"]
    assert parts == [{"part_number": 1, "etag": "kept"}, {"part_number": 2, "etag": "new"}]


def test_upload_parts_gives_up_after_the_attempts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(uploads.time, "sleep", lambda s: None)
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaa")
    monkeypatch.setattr(uploads, "raw_client", lambda: _client(lambda request: httpx.Response(500)))
    with pytest.raises(uploads.PartUploadError, match="part 1 failed"):
        uploads.upload_parts(archive, 4, {1: "https://s.test/1"}, attempts=2)


def test_submission_upload_saves_finished_parts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaabbbb")
    state_file = tmp_path / "up.json"
    state_file.write_text(json.dumps({"upload_id": "up"}), encoding="utf-8")
    info = {"upload_id": "up", "part_size": 4,
            "parts": [{"part_number": 1, "url": "https://s.test/1"}, {"part_number": 2, "url": "https://s.test/2"}]}
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, headers={"ETag": f'"{request.content.decode()}"'})

    monkeypatch.setattr(uploads, "raw_client", lambda: _client(handler))
    first = submission._upload_parts(info, archive, state_file)
    assert json.loads(state_file.read_text())["parts"] == {"1": "aaaa", "2": "bbbb"}
    sent.clear()
    assert submission._upload_parts(info, archive, state_file) == first
    assert sent == []  # a resume re-sends nothing that is already stored


# ------------------------------------------------------------------ safe extraction

def _zip(path: Path, entries: dict[str, bytes], link: str | None = None) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
    return path


@pytest.mark.parametrize("name", ["../escaped.txt", "/abs.txt", "a/../../escaped.txt", "c:/x.txt"])
def test_safe_extract_refuses_unsafe_zip_names(tmp_path: Path, name: str):
    archive = _zip(tmp_path / "evil.zip", {name: b"bad"})
    with pytest.raises(UnsafeArchive):
        safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "escaped.txt").exists()
    assert not list((tmp_path / "out").iterdir())  # nothing is written before every member is checked


def test_safe_extract_refuses_zip_symlinks(tmp_path: Path):
    archive = _zip(tmp_path / "link.zip", {"ok.txt": b"ok"}, link="link")
    with pytest.raises(UnsafeArchive, match="only files and folders"):
        safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "out" / "ok.txt").exists()


def test_safe_extract_unpacks_a_good_zip(tmp_path: Path):
    archive = _zip(tmp_path / "good.zip", {"a/b.txt": b"ok"})
    assert (safe_extract(archive, tmp_path / "out") / "a" / "b.txt").read_text() == "ok"


# ------------------------------------------------------------------ credentials

def test_save_credentials_replaces_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    config.save_credentials({"api_key": "unidroid_one"})
    config.save_credentials({"api_key": "unidroid_two"})
    assert config.load_credentials() == {"api_key": "unidroid_two"}
    assert [p.name for p in tmp_path.iterdir()] == ["credentials.json"]


def test_save_credentials_warns_when_it_cannot_restrict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    monkeypatch.setattr(config, "_restrict_to_current_user", lambda path: False)
    with pytest.warns(UserWarning, match="restrict"):
        config.save_credentials({"api_key": "unidroid_x"})
    assert config.load_credentials()["api_key"] == "unidroid_x"


# ------------------------------------------------------------------ confirmations

@pytest.fixture()
def requests_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path))
    monkeypatch.setenv("UNIDROID_API_KEY", "unidroid_k")
    seen: list[tuple[str, str]] = []

    def request(self, method, path, **kwargs):
        seen.append((method, path))
        return {"id": "robot-demo", "status": "archived"}

    monkeypatch.setattr(http.Api, "request", request)
    return seen


@pytest.mark.parametrize("args", [
    ["account", "coldkey", "remove", "5Abc"],
    ["auth", "keys", "delete", "7"],
    ["dataset", "discard", "robot-demo"],
    ["dataset", "archive", "robot-demo"],
])
def test_destructive_commands_ask_first(requests_seen, args: list[str]):
    runner = CliRunner()
    declined = runner.invoke(cli.app, args, input="n\n")
    assert declined.exit_code != 0 and requests_seen == []
    accepted = runner.invoke(cli.app, args, input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert len(requests_seen) == 1
    requests_seen.clear()
    assert runner.invoke(cli.app, [*args, "--yes"]).exit_code == 0
    assert len(requests_seen) == 1


def test_signed_request_uses_canonical_json_and_omits_bearer_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    seen = []

    def fake_send(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(http, "TRANSPORT", httpx.MockTransport(fake_send))
    signer = type("S", (), {"ss58": "5Fake", "sign": lambda self, msg: msg.decode("utf-8").splitlines()[-1]})()
    client = http.Api(api_url="https://api.example", api_key="secret-bearer-key", require_key=False)
    assert client.signed_request(signer, "POST", "/v1/validator/submissions/1/fetch", {"token": True, "bundle": True}) == {"ok": True}
    req = seen[0]
    assert req.content == b'{"bundle":true,"token":true}'
    assert "Authorization" not in req.headers
    assert req.headers["X-Hotkey"] == "5Fake"
