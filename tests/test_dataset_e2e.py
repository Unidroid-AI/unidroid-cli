"""udcli dataset against the real backend app in-process, plus unit tests for the transfer helpers."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

pytest.importorskip("unidroid_backend")
pytest.importorskip("sr25519")

from test_backend_e2e import ADMIN, api_key, backend, run, signup  # noqa: E402, F401

from unidroid_cli import cli, dataset  # noqa: E402

TAO = 1_000_000_000
MIB = 1024 * 1024
LINK = "https://huggingface.co/datasets/unidroid/robot-demo-sample"


@pytest.fixture(autouse=True)
def wide_terminal(monkeypatch: pytest.MonkeyPatch):
    """Tables must not wrap in captured output. Rich honors a width only when the height is set too."""
    for console in (cli.console, cli.err):
        monkeypatch.setattr(console, "width", 300)
        monkeypatch.setattr(console, "height", 50)


def make_folder(root: Path) -> Path:
    (root / "data").mkdir(parents=True)
    (root / "meta").mkdir()
    (root / "data" / "episode_000000.bin").write_bytes(bytes(range(256)) * 12_000)  # ~3 MB
    (root / "meta" / "info.json").write_text(json.dumps({"fps": 30}))
    return root


def failure(result) -> str:
    """What a failed command said. The runner calls the app directly, so errors are exceptions, not output."""
    return f"{result.exception or ''} {result.output}"


def login_as(client, session: str) -> None:
    run("auth", "login", "--key", api_key(client, session))


def role(client, admin_token: str, user: dict, new_role: str) -> None:
    r = client.post(f"/v1/admin/users/{user['user']['id']}/role", headers={"Authorization": f"Bearer {admin_token}"},
                    json={"role": new_role})
    assert r.status_code == 200, r.text


def test_dataset_lifecycle_through_the_cli(backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client, *_ = backend
    from unidroid_backend.config import get_settings

    monkeypatch.setattr(get_settings(), "dataset_part_size", MIB)
    root = signup(client, ADMIN)
    admin = signup(client, "admin@x.test")
    buyer = signup(client, "buyer@x.test")
    role(client, root["token"], admin, "admin")
    folder = make_folder(tmp_path / "robot-demo")

    # A regular account cannot upload; an admin can, and the dataset waits for a super admin.
    login_as(client, buyer["token"])
    out = run("dataset", "upload", str(folder), "--license", "MIT", "--price", "0.5", "--confirm-rights", ok=False)
    assert out.exit_code == 1 and "only admins and super admins" in failure(out)
    login_as(client, admin["token"])
    out = run("dataset", "upload", str(folder), "--license", "MIT", "--price", "0.5", "--name", "Robot [demo]",
              "--preview-url", LINK, "--info", "episodes=12", "--confirm-rights")
    assert "robot-demo: pending_approval" in out.output
    assert "pending_approval" in run("dataset", "uploads").output
    bad = run("dataset", "upload", str(folder), "--license", "MIT", "--price", "-1", "--confirm-rights", ok=False)
    assert bad.exit_code == 1 and "zero or more" in failure(bad)
    approve = run("dataset", "approve", "robot-demo", ok=False)
    assert approve.exit_code == 1 and "super_admin" in failure(approve)

    # Super admin approves it from the queue.
    login_as(client, root["token"])
    assert "robot-demo" in run("dataset", "pending").output
    assert "robot-demo: approved" in run("dataset", "approve", "robot-demo").output
    assert "robot-demo" not in run("dataset", "pending").output

    # Anyone can browse, with no login.
    run("auth", "logout")
    assert "robot-demo" in run("dataset", "list").output
    info = run("dataset", "info", "robot-demo").output
    assert "0.5000 TAO" in info and LINK in info and "episodes: 12" in info and "udcli auth login" in info
    out = run("dataset", "download", "robot-demo", "--out", str(tmp_path / "dl"), ok=False)
    assert out.exit_code == 1 and "not logged in" in failure(out)
    assert run("dataset", "buy", "robot-demo", "--yes", ok=False).exit_code == 1

    # A buyer without funds is told how much is missing; with funds the purchase goes through once.
    login_as(client, buyer["token"])
    out = run("dataset", "download", "robot-demo", "--out", str(tmp_path / "dl"), ok=False)
    assert out.exit_code == 1 and "purchase required" in failure(out)
    out = run("dataset", "buy", "robot-demo", "--yes", ok=False)
    assert out.exit_code == 1 and "not enough balance" in failure(out)
    r = client.post("/v1/admin/ledger/adjust", headers={"Authorization": f"Bearer {root['token']}"},
                    json={"user_id": buyer["user"]["id"], "amount_rao": 2 * TAO, "note": "test"})
    assert r.status_code == 200
    assert "Bought" in run("dataset", "buy", "robot-demo", "--yes").output
    assert "1.5000 TAO" in run("account", "balance").output
    assert "already own" in run("dataset", "buy", "robot-demo", "--yes").output
    assert "robot-demo" in run("dataset", "mine").output

    # Download, verify and unpack.
    out_dir = tmp_path / "dl"
    out = run("dataset", "download", "robot-demo", "--out", str(out_dir), "--extract")
    archive = out_dir / "robot-demo.zip"
    assert archive.is_file() and "sha256 verified" in out.output
    assert (out_dir / "robot-demo" / "meta" / "info.json").read_text() == json.dumps({"fps": 30})
    assert (out_dir / "robot-demo" / "data" / "episode_000000.bin").stat().st_size == 256 * 12_000

    # An interrupted download resumes from the partial file.
    whole = archive.read_bytes()
    archive.unlink()
    part = out_dir / "robot-demo.zip.part"
    part.write_bytes(whole[: len(whole) // 2])
    run("dataset", "download", "robot-demo", "--out", str(out_dir))
    assert archive.read_bytes() == whole and not part.exists()
    # A corrupt partial file is detected, removed, and the next run succeeds.
    archive.unlink()
    part.write_bytes(b"\0" * (len(whole) // 2))
    bad = run("dataset", "download", "robot-demo", "--out", str(out_dir), ok=False)
    assert bad.exit_code == 1 and "sha256 mismatch" in failure(bad) and not part.exists()
    run("dataset", "download", "robot-demo", "--out", str(out_dir))
    assert archive.read_bytes() == whole
    # An intact copy is reused without downloading again.
    before = archive.stat().st_mtime_ns
    run("dataset", "download", "robot-demo", "--out", str(out_dir))
    assert archive.stat().st_mtime_ns == before

    # Prices and archiving.
    login_as(client, admin["token"])
    assert "2.0000 TAO" in run("dataset", "set-price", "robot-demo", "2").output
    login_as(client, root["token"])
    assert "archived" in run("dataset", "archive", "robot-demo").output
    login_as(client, buyer["token"])
    assert "robot-demo" not in run("dataset", "list").output
    run("dataset", "download", "robot-demo", "--out", str(out_dir), "--force")
    login_as(client, root["token"])
    assert "approved" in run("dataset", "restore", "robot-demo").output


def test_upload_resumes_after_an_interruption(backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client, *_ = backend
    from unidroid_backend.config import get_settings

    monkeypatch.setattr(get_settings(), "dataset_part_size", MIB)
    root = signup(client, ADMIN)
    login_as(client, root["token"])
    folder = make_folder(tmp_path / "big-demo")  # about 3 MB: three 1 MiB parts
    real = dataset._put_part

    def flaky(api, http, dataset_id, path, number, part_size, url, attempts):
        if number == 3:
            raise dataset.DatasetError("connection dropped")
        return real(api, http, dataset_id, path, number, part_size, url, attempts)

    monkeypatch.setattr(dataset, "_put_part", flaky)
    args = ("dataset", "upload", str(folder), "--license", "MIT", "--price", "0", "--jobs", "1", "--confirm-rights")
    out = run(*args, ok=False)
    assert out.exit_code == 1 and "connection dropped" in failure(out)
    state = client.get("/v1/datasets/uploads/big-demo", headers={
        "Authorization": f"Bearer {api_key(client, root['token'])}"}).json()
    assert state["dataset"]["status"] == "uploading" and len(state["uploaded_parts"]) == 2

    monkeypatch.setattr(dataset, "_put_part", real)
    out = run(*args)
    assert "Resuming: 2/3 parts already stored" in out.output and "big-demo: approved" in out.output
    assert client.get("/v1/datasets/big-demo").json()["price_rao"] == 0


def test_price_conversion_and_sizes():
    assert dataset.tao_to_rao("0.25") == 250_000_000
    assert dataset.tao_to_rao("1") == TAO
    assert dataset.tao_to_rao("0.000000001") == 1
    for bad in ("abc", "-1", "nan", "inf", "0.0000000001"):
        with pytest.raises(dataset.DatasetError):
            dataset.tao_to_rao(bad)
    assert dataset.human_size(999) == "999 B" and dataset.human_size(1_500_000) == "1.50 MB"


def test_extract_refuses_paths_outside_the_target(tmp_path: Path):
    archive = tmp_path / "evil.tar"
    with tarfile.open(archive, "w") as tar:
        item = tarfile.TarInfo("../escaped.txt")
        item.size = 3
        tar.addfile(item, io.BytesIO(b"bad"))
    with pytest.raises(dataset.DatasetError, match="outside"):
        dataset.extract(archive, tmp_path / "out")
    assert not (tmp_path / "escaped.txt").exists()

    links = tmp_path / "links.tar"
    with tarfile.open(links, "w") as tar:
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    with pytest.raises(dataset.DatasetError, match="only files and folders"):
        dataset.extract(links, tmp_path / "out2")

    good = tmp_path / "good.tar.gz"
    with tarfile.open(good, "w:gz") as tar:
        item = tarfile.TarInfo("a/b.txt")
        item.size = 2
        tar.addfile(item, io.BytesIO(b"ok"))
    assert (dataset.extract(good, tmp_path / "fine") / "a" / "b.txt").read_text() == "ok"


def test_detect_format():
    assert dataset.detect_format(Path("x.tar.gz")) == "tar.gz" and dataset.detect_format(Path("X.TGZ")) == "tar.gz"
    assert dataset.detect_format(Path("x.zip")) == "zip" and dataset.detect_format(Path("x.tar")) == "tar"
    with pytest.raises(dataset.DatasetError):
        dataset.detect_format(Path("x.rar"))
