"""udcli dataset against the real backend app in-process, plus unit tests for the transfer helpers."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

pytest.importorskip("unidroid_backend")
pytest.importorskip("sr25519")

from test_backend_e2e import ADMIN, api_key, backend, credit_usd, run, signup  # noqa: E402, F401

from unidroid_cli import cli, dataset  # noqa: E402

USD = 1_000_000  # micro-dollars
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
    folder = make_folder(tmp_path / "robot-demo")

    # A regular account cannot upload; a team or an admin can, and the dataset waits for a super admin.
    login_as(client, buyer["token"])
    out = run("dataset", "upload", str(folder), "--license", "MIT", "--price", "0.5", "--confirm-rights", ok=False)
    assert out.exit_code == 1 and "only teams and admins" in failure(out)
    role(client, root["token"], admin, "team")  # one account in turn: signups are rate limited
    login_as(client, admin["token"])
    out = run("dataset", "upload", str(folder), "--id", "team-demo", "--license", "MIT", "--price", "0.5", "--confirm-rights")
    assert "team-demo: pending_approval" in out.output
    assert "team-demo" in run("dataset", "uploads").output
    role(client, root["token"], admin, "admin")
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
    assert "$0.50" in info and LINK in info and "episodes: 12" in info and "udcli auth login" in info
    out = run("dataset", "download", "robot-demo", "--out", str(tmp_path / "dl"), ok=False)
    assert out.exit_code == 1 and "not logged in" in failure(out)
    assert run("dataset", "buy", "robot-demo", "--yes", ok=False).exit_code == 1

    # A buyer without funds is told how much is missing; with funds the purchase goes through once.
    login_as(client, buyer["token"])
    out = run("dataset", "download", "robot-demo", "--out", str(tmp_path / "dl"), ok=False)
    assert out.exit_code == 1 and "purchase required" in failure(out)
    out = run("dataset", "buy", "robot-demo", "--yes", ok=False)
    assert out.exit_code == 1 and "not enough balance" in failure(out) and "by card" not in failure(out)
    monkeypatch.setenv("UNIDROID_STRIPE_MODE", "fake")
    monkeypatch.setenv("UNIDROID_CARD_MIN_USD", "0.5")
    get_settings.cache_clear()
    out = run("dataset", "buy", "robot-demo", "--yes", ok=False)
    assert out.exit_code == 1 and "unidroid.ai/datasets/robot-demo" in "".join(failure(out).split())
    monkeypatch.delenv("UNIDROID_STRIPE_MODE")
    get_settings.cache_clear()
    from unidroid_backend.db import get_sessionmaker
    from unidroid_backend.services import ledger

    with get_sessionmaker()() as db:  # test funds straight through the ledger (adjustments need two admins)
        ledger.credit_user(db, buyer["user"]["id"], 2 * USD, kind="adjustment", ref="test-funds:buyer", note="test")
        db.commit()
    assert "Bought" in run("dataset", "buy", "robot-demo", "--yes").output
    assert "$1.50" in run("account", "balance").output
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
    assert "$2.00" in run("dataset", "set-price", "robot-demo", "2").output
    login_as(client, root["token"])
    assert "archived" in run("dataset", "archive", "robot-demo", "--yes").output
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
    from udbench import transfer

    real = transfer._put_part

    def flaky(client, path, number, part_size, url, attempts, refresh):
        if number == 3:
            raise transfer.PartUploadError(number, "connection dropped")
        return real(client, path, number, part_size, url, attempts, refresh)

    monkeypatch.setattr(transfer, "_put_part", flaky)
    args = ("dataset", "upload", str(folder), "--license", "MIT", "--price", "0", "--jobs", "1", "--confirm-rights")
    out = run(*args, ok=False)
    assert out.exit_code == 1 and "connection dropped" in failure(out)
    state = client.get("/v1/datasets/uploads/big-demo", headers={
        "Authorization": f"Bearer {api_key(client, root['token'])}"}).json()
    assert state["dataset"]["status"] == "uploading" and len(state["uploaded_parts"]) == 2

    monkeypatch.setattr(transfer, "_put_part", real)
    out = run(*args)
    assert "Resuming: 2/3 parts already stored" in out.output and "big-demo: approved" in out.output
    assert client.get("/v1/datasets/big-demo").json()["price"]["amount"] == 0


def test_price_conversion_and_sizes():
    assert dataset.price_to_micro_usd("0.25") == 250_000
    assert dataset.price_to_micro_usd("$12.50") == 12_500_000
    assert dataset.price_to_micro_usd("1") == USD
    assert dataset.price_to_micro_usd("0") == 0
    for bad in ("abc", "-1", "nan", "inf", "0.001"):
        with pytest.raises(dataset.DatasetError):
            dataset.price_to_micro_usd(bad)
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
    # an archive that brings its own folder is not put into a second one of the same name
    assert dataset.extract(good, tmp_path / "x" / "a") == tmp_path / "x" / "a"
    assert (tmp_path / "x" / "a" / "b.txt").read_text() == "ok"


def test_detect_format():
    assert dataset.detect_format(Path("x.tar.gz")) == "tar.gz" and dataset.detect_format(Path("X.TGZ")) == "tar.gz"
    assert dataset.detect_format(Path("x.zip")) == "zip" and dataset.detect_format(Path("x.tar")) == "tar"
    with pytest.raises(dataset.DatasetError):
        dataset.detect_format(Path("x.rar"))


def _sample_png(color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    from PIL import Image

    im = Image.new("RGB", (640, 360), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def make_lerobot_folder(root: Path, episodes: int = 5) -> Path:
    (root / "meta").mkdir(parents=True)
    (root / "data" / "chunk-000").mkdir(parents=True)
    (root / "videos" / "chunk-000" / "observation.images.top").mkdir(parents=True)
    (root / ".DS_Store").write_bytes(b"junk")

    (root / "meta" / "info.json").write_text(json.dumps({
        "codebase_version": "v2.1",
        "robot_type": "franka",
        "fps": 30,
        "total_episodes": episodes,
        "total_frames": episodes * 100,
        "total_videos": episodes,
        "splits": {"train": f"0:{episodes}"},
        "features": {
            "observation.images.top": {"dtype": "video", "shape": [480, 640, 3]},
            "action": {"dtype": "float32", "shape": [7]},
        },
    }), encoding="utf-8")
    (root / "meta" / "tasks.jsonl").write_text(
        json.dumps({"task_index": 0, "task": "pick up the red cube"}) + "\n", encoding="utf-8"
    )
    ep_lines = [
        json.dumps({"episode_index": i, "tasks": ["pick up the red cube"], "length": 100})
        for i in range(episodes)
    ]
    (root / "meta" / "episodes.jsonl").write_text("\n".join(ep_lines) + "\n", encoding="utf-8")

    fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256
    for i in range(episodes):
        rows = "\n".join(json.dumps({"episode_index": i, "frame_index": f}) for f in range(100)) + "\n"
        (root / "data" / "chunk-000" / f"episode_{i:06d}.jsonl").write_text(rows, encoding="utf-8")
        (root / "videos" / "chunk-000" / "observation.images.top" / f"episode_{i:06d}.mp4").write_bytes(fake_mp4)
    return root


def test_upload_with_hf_n_episode_sample_and_media(backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    import zipfile

    from unidroid_backend.services import media as backend_media
    from unidroid_cli import hfrepo

    client, *_ = backend
    root = signup(client, ADMIN)
    login_as(client, root["token"])

    # Allow video upload even on test machines without ffmpeg installed.
    monkeypatch.setattr(backend_media, "prepare_video", lambda data: data)

    pushed: dict = {}

    def fake_verify(token: str) -> dict:
        if token == "hf_readonly":
            raise hfrepo.HfRepoError("this Hugging Face token is read-only; pass a token with write permission")
        return {"name": "unidroid", "auth": {"accessToken": {"role": "write"}}}

    def fake_push_sample(repo: str, files: dict[str, Path], token: str, *, private: bool = False,
                         message: str = "") -> tuple[str, str]:
        pushed["repo"] = repo
        pushed["token"] = token
        pushed["private"] = private
        pushed["files"] = {k: Path(v).read_bytes() for k, v in files.items()}
        return "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4", hfrepo.dataset_url(repo)

    monkeypatch.setattr(hfrepo, "verify_write_token", fake_verify)
    monkeypatch.setattr(hfrepo, "push_dataset_sample", fake_push_sample)

    folder = make_lerobot_folder(tmp_path / "franka-cube", episodes=5)
    # Place thumbnail and preview clip right inside the folder to verify they are excluded from the paid ZIP!
    thumb = folder / "cover.png"
    thumb.write_bytes(_sample_png())
    clip = folder / "preview.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x01" * 200)

    # Read-only HF token fails immediately at preflight before zipping or uploading.
    bad_tok = run(
        "dataset", "upload", str(folder), "--license", "CC-BY-4.0", "--price", "1.5",
        "--hf-repo", "unidroid/franka-cube-sample", "--hf-token", "hf_readonly",
        "--sample-episodes", "2", "--confirm-rights", ok=False,
    )
    assert bad_tok.exit_code == 1 and "read-only" in failure(bad_tok)

    # Upload 2 episodes (sliced to 25 frames each) to HF + full 5-episode ZIP + thumbnail + video clip.
    # Omit --sample-frames on the first run so MP4s need no local ffmpeg, then test --sample-frames separately.
    out = run(
        "dataset", "upload", str(folder),
        "--license", "CC-BY-4.0",
        "--price", "1.5",
        "--hf-repo", "https://huggingface.co/datasets/unidroid/franka-cube-sample",
        "--hf-token", "hf_write_ok",
        "--sample-episodes", "2", "--sample-seed", "3",
        "--thumbnail", str(thumb),
        "--video", str(clip),
        "--confirm-rights",
    )
    assert "Sample preview -> https://huggingface.co/datasets/unidroid/franka-cube-sample" in out.output
    assert "Attached thumbnail" in out.output and "Attached preview clip" in out.output
    assert "franka-cube: approved" in out.output

    # Check what was pushed to Hugging Face: exactly the 2 randomly picked episodes, rewritten meta, Dataset Card.
    from unidroid_cli.dataset_sample import pick_episodes
    picked, _ = pick_episodes(list(range(5)), 2, seed=3)
    assert "Randomly picked episodes: " + ", ".join(map(str, picked)) + " (repeat with --sample-seed 3)" in out.output
    assert pushed["repo"] == "unidroid/franka-cube-sample" and pushed["private"] is False
    hf_paths = set(pushed["files"])
    for i in range(5):
        assert (f"data/chunk-000/episode_{i:06d}.jsonl" in hf_paths) == (i in picked)
        assert (f"videos/chunk-000/observation.images.top/episode_{i:06d}.mp4" in hf_paths) == (i in picked)
    assert "README.md" in hf_paths and b"license: cc-by-4.0" in pushed["files"]["README.md"]
    card = pushed["files"]["README.md"].decode()
    assert "selected uniformly at random" in card and "Synthetic (simulation)" in card  # the default origin
    assert "| `observation.images.top` | video | 480 × 640 × 3 |" in card and "| `action` | float32 | 7 |" in card
    assert "## Example Instructions" in card and "- pick up the red cube" in card
    assert "![franka-cube](assets/cover.png)" in card and "assets/cover.png" in pushed["files"]
    assert 'LeRobotDataset("unidroid/franka-cube-sample")' in card
    sample_info = json.loads(pushed["files"]["meta/info.json"])
    assert sample_info["total_episodes"] == 2 and sample_info["total_frames"] == 200
    assert ("splits" in sample_info) == (picked == [0, 1])
    ep_rows = [json.loads(line) for line in pushed["files"]["meta/episodes.jsonl"].decode().splitlines() if line]
    assert [r["episode_index"] for r in ep_rows] == picked

    # Check catalog view & `udcli dataset info` output.
    shown = client.get("/v1/datasets/franka-cube").json()
    assert shown["preview_url"] == "https://huggingface.co/datasets/unidroid/franka-cube-sample"
    assert shown["cover_url"].startswith("/v1/media/datasets/franka-cube/cover_")
    assert shown["video_url"].startswith("/v1/media/datasets/franka-cube/video_")
    assert shown["info"]["episodes"] == 5 and shown["info"]["sample_episodes"] == 2
    assert shown["info"]["fps"] == 30 and shown["info"]["cameras"] == 1
    # LeRobot's robot_type is the robot's name; the type, tasks and camera views come from the metadata.
    assert (shown["robot"], shown["robot_type"]) == ("franka", "arm")
    assert shown["tasks"] == ["pick_place"] and shown["camera_views"] == ["overhead"]
    listed = json.loads(run("dataset", "list", "--robot-type", "arm", "--task", "pick_place", "--camera", "overhead",
                            "--json").output)
    assert [d["id"] for d in listed["items"]] == ["franka-cube"]
    assert json.loads(run("dataset", "list", "--camera", "wrist", "--json").output)["total"] == 0
    run("dataset", "edit", "franka-cube", "--gripper", "Robotiq 2F85", "--task", "stacking", "--task", "sorting")
    assert "gripper: robotiq-2f85" in run("dataset", "info", "franka-cube").output
    assert client.get("/v1/datasets/franka-cube").json()["tasks"] == ["stacking", "sorting"]
    info_out = run("dataset", "info", "franka-cube").output
    assert shown["cover_url"] in info_out and shown["video_url"] in info_out

    # Check the full archive in storage: contains all 5 episodes, excludes .DS_Store, cover.png and preview.mp4.
    dl_dir = tmp_path / "dl-full"
    run("dataset", "download", "franka-cube", "--out", str(dl_dir))
    with zipfile.ZipFile(dl_dir / "franka-cube.zip") as zf:
        names = set(zf.namelist())
    assert len([n for n in names if n.startswith("data/chunk-000/episode_")]) == 5
    assert ".DS_Store" not in names and "cover.png" not in names and "preview.mp4" not in names

    # Standalone `udcli dataset media` replaces and removes media cleanly.
    thumb2 = tmp_path / "cover2.png"
    thumb2.write_bytes(_sample_png((200, 50, 50)))
    replaced = run("dataset", "media", "franka-cube", "--thumbnail", str(thumb2)).output
    assert "Uploaded thumbnail" in replaced
    assert client.get("/v1/datasets/franka-cube").json()["cover_url"] != shown["cover_url"]
    run("dataset", "media", "franka-cube", "--remove-thumbnail", "--remove-video")
    cleared = client.get("/v1/datasets/franka-cube").json()
    assert cleared["cover_url"] is None and cleared["video_url"] is None


def test_sample_builder_frame_slicing(tmp_path: Path):
    from unidroid_cli import dataset_sample

    src = tmp_path / "traj-set"
    (src / "meta").mkdir(parents=True)
    (src / "data").mkdir(parents=True)
    (src / "meta" / "info.json").write_text(json.dumps({"fps": 20, "total_episodes": 3, "total_frames": 300}))
    (src / "meta" / "episodes.jsonl").write_text(
        "\n".join(json.dumps({"episode_index": i, "length": 100}) for i in range(3)) + "\n"
    )
    for i in range(3):
        (src / "data" / f"episode_{i:06d}.jsonl").write_text(
            "\n".join(json.dumps({"step": s}) for s in range(100)) + "\n"
        )

    sample = dataset_sample.build_sample(
        src, tmp_path / "out", sample_episodes=2, sample_frames=15, seed=1,
        dataset_id="traj-set", name="Traj Set", license_name="MIT",
    )
    assert sample.sampled_episodes == 2 and sample.sampled_frames == 30
    assert len(sample.episode_indices) == 2 and sample.seed == 1
    lines_ep0 = sample.files[f"data/episode_{sample.episode_indices[0]:06d}.jsonl"].read_text().splitlines()
    assert len(lines_ep0) == 15
    patched_info = json.loads(sample.files["meta/info.json"].read_text())
    assert patched_info["total_episodes"] == 2 and patched_info["total_frames"] == 30



def test_sample_episodes_are_picked_at_random_and_repeatable():
    from unidroid_cli.dataset_sample import pick_episodes

    keys = list(range(1000))
    a, seed = pick_episodes(keys, 100)
    assert len(a) == 100 and a == sorted(a) and len(set(a)) == 100
    assert a != keys[:100]  # not simply the first 100 episodes
    assert pick_episodes(keys, 100, seed) == (a, seed)  # the printed seed repeats the pick
    assert pick_episodes(keys, 100, seed + 1)[0] != a
    assert pick_episodes([4, 9], 5)[0] == [4, 9]  # asking for more than exist returns them all


def test_tasks_and_camera_views_are_read_from_the_metadata():
    from unidroid_cli.dataset_sample import camera_views, task_words

    # The camera names of the Franka tabletop datasets, and other common LeRobot ones.
    assert camera_views([f"observation.images.cam_{c}" for c in ("exterior_left", "exterior_right", "wrist", "front")]) \
        == ["wrist", "front", "side"]
    assert camera_views(["observation.images.left_wrist", "observation.images.cam_high"]) == ["wrist", "overhead"]
    assert camera_views(["observation.images.laptop"]) == []  # not "top"
    assert camera_views(["overhead_cam"]) == ["overhead"] and camera_views(["head_rgb"]) == ["head"]
    assert task_words(["Stack the mugs", "Take the bananas out", "Put the open box down"]) == [
        "pick_place", "stacking", "packing"]
    assert task_words(["Pick up a fruit"] * 99 + ["Pour the water"]) == ["pick_place"]  # one in a hundred is noise
    assert task_words([]) == []


def test_action_space_is_only_read_when_the_names_say_it():
    from unidroid_cli.dataset_sample import action_space

    assert action_space([*(f"panda_joint{i}_target" for i in range(1, 8)), "gripper_close"]) == "joint_pos"
    for names in (["x", "y", "z", "gripper"], ["joint_1_velocity"], ["joint1_delta_pos"], ["gripper"], {"a": 1}, None):
        assert action_space(names) == "", names


def test_paid_datasets_default_to_the_commercial_license(backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    from unidroid_cli import hfrepo

    client, *_ = backend
    login_as(client, signup(client, ADMIN)["token"])
    pushed: dict = {}

    def push(repo, files, token, *, private=False, message=""):
        pushed["card"] = Path(files["README.md"]).read_text(encoding="utf-8")
        return "a" * 40, hfrepo.dataset_url(repo)

    monkeypatch.setattr(hfrepo, "verify_write_token", lambda token: {})
    monkeypatch.setattr(hfrepo, "push_dataset_sample", push)
    folder = make_lerobot_folder(tmp_path / "cube", episodes=3)
    run("dataset", "upload", str(folder), "--id", "paid-set", "--price", "10", "--hf-repo", "unidroid/cube",
        "--hf-token", "hf_ok", "--environment", "kitchen", "--confirm-rights")
    d = client.get("/v1/datasets/paid-set").json()
    assert d["license"] == "Unidroid-Commercial-1.0" and d["data_format"] == "lerobot"
    assert d["environments"] == ["kitchen"] and d["info"]["action_dim"] == 7 and d["action_space"] == ""
    # The public sample stays open, and its card does not say the paid dataset is.
    assert "license: cc-by-4.0" in pushed["card"] and "The same license applies" not in pushed["card"]
    assert "sold separately under **Unidroid-Commercial-1.0**" in pushed["card"]

    out = run("dataset", "upload", str(folder), "--id", "open-set", "--price", "10", "--license", "CC-BY-4.0",
              "--confirm-rights").output
    assert "any buyer may publish this paid dataset" in " ".join(out.split())
    run("dataset", "upload", str(folder), "--id", "free-set", "--price", "0", "--confirm-rights")
    assert client.get("/v1/datasets/free-set").json()["license"] == "CC-BY-4.0"


def test_an_asset_pack_from_upload_to_a_new_version(backend, tmp_path: Path):
    client, *_ = backend
    root, buyer = signup(client, ADMIN), signup(client, "buyer@x.test")
    first, second = tmp_path / "kitchen-assets.zip", tmp_path / "next.zip"
    dataset.build_archive(make_folder(tmp_path / "a"), first)
    (tmp_path / "a" / "CHANGES.md").write_text("Fixed the kettle.")
    dataset.build_archive(tmp_path / "a", second)

    login_as(client, root["token"])
    out = run("dataset", "upload", str(first), "--type", "asset_pack", "--price", "0", "--info", "objects=3",
              "--confirm-rights")
    assert "kitchen-assets: approved" in out.output and "nobody can buy it yet" in out.output
    assert "kitchen-assets" not in run("dataset", "list").output
    listed = run("dataset", "list", "--type", "asset_pack").output
    assert "kitchen-assets" in listed and "not for sale yet" in listed and "free" not in listed
    assert "price above 0" in failure(run("dataset", "sell", "kitchen-assets", "-y", ok=False))
    run("dataset", "set-price", "kitchen-assets", "2")

    credit_usd(buyer["user"]["id"], 5 * USD, "test-funds:pack-buyer")
    login_as(client, buyer["token"])
    assert "not for sale yet" in failure(run("dataset", "buy", "kitchen-assets", "-y", ok=False))
    assert "not for sale yet" in failure(run("dataset", "download", "kitchen-assets", "-o", str(tmp_path), ok=False))
    login_as(client, root["token"])
    assert "is for sale" in run("dataset", "sell", "kitchen-assets", "-y").output

    login_as(client, buyer["token"])
    out = run("dataset", "buy", "kitchen-assets", "-y").output
    assert "Bought" in out and "licenses/commercial-assets" in out
    got = tmp_path / "got"
    run("dataset", "download", "kitchen-assets", "-o", str(got))
    assert (got / "kitchen-assets.zip").read_bytes() == first.read_bytes()
    assert "1.0 (current)" in run("dataset", "versions", "kitchen-assets").output

    login_as(client, root["token"])
    out = run("dataset", "add-version", "kitchen-assets", str(second), "--version", "1.1", "--note", "Fixed the kettle.")
    assert "1.1: ready" in out.output
    assert "told by email: 1" in run("dataset", "publish-version", "kitchen-assets", "1.1", "-y").output
    run("dataset", "stop-selling", "kitchen-assets", "-y")

    login_as(client, buyer["token"])
    run("dataset", "download", "kitchen-assets", "-o", str(got), "--extract")
    assert (got / "kitchen-assets-1.1.zip").read_bytes() == second.read_bytes()
    assert (got / "kitchen-assets" / "CHANGES.md").read_text() == "Fixed the kettle."
    run("dataset", "download", "kitchen-assets", "-o", str(tmp_path / "old"), "--version", "1.0")
    assert (tmp_path / "old" / "kitchen-assets.zip").read_bytes() == first.read_bytes()
    assert "Fixed the kettle." in run("dataset", "versions", "kitchen-assets").output
