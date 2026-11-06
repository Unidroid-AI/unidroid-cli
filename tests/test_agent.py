"""brain-comm submission folders: weight hashes in agent.yaml, offline checks and the deterministic bundle."""

from __future__ import annotations

import hashlib
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner
from unidroid_cli import agent, protocol
from unidroid_cli.cli import app

BRAIN_COMM = Path(__file__).resolve().parents[2] / "brain-comm"

AGENT_YAML = """entry: policy:Brain
horizon: 15
action_dim: 8
# The policy reads two cameras.
observation:
  cameras: cam_exterior_left,cam_wrist
weights:
  params/_METADATA: 0000000000000000000000000000000000000000000000000000000000000abc
parent_submission: null
"""


def make_submission(root: Path) -> Path:
    files = {
        "agent.yaml": AGENT_YAML.encode(),
        "brain/policy.py": b"class Brain:\n    pass\n",
        "brain/__pycache__/policy.cpython-311.pyc": b"junk",
        "train/README.md": b"# Fine-tuning\n",
        "weights/params/_METADATA": b'{"tree": 1}',
        "weights/params/d/0": b"w" * 5000,
        "weights/assets/droid.lock": b"",
        "weights/params/._CHECKPOINT_METADATA.swp": b"vim",
        "weights/.DS_Store": b"mac",
        ".gitignore": b"weights/\n",
    }
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


def test_hash_rewrites_only_the_weights_block(tmp_path: Path):
    root = make_submission(tmp_path / "sub")
    runner = CliRunner()
    r = runner.invoke(app, ["submission", "hash", "--path", str(root), "--check"])
    assert r.exit_code == 1
    r = runner.invoke(app, ["submission", "hash", "--path", str(root)])
    assert r.exit_code == 0, r.output
    text = (root / "agent.yaml").read_text()
    assert "# The policy reads two cameras." in text and text.endswith("parent_submission: null\n")
    config = agent.load_yaml(text)
    assert set(config["weights"]) == {"params/_METADATA", "params/d/0", "assets/droid.lock"}
    assert config["weights"]["params/d/0"] == hashlib.sha256(b"w" * 5000).hexdigest()
    assert config["observation"]["cameras"] == "cam_exterior_left,cam_wrist"
    assert runner.invoke(app, ["submission", "hash", "--path", str(root), "--check"]).exit_code == 0
    assert agent.rewrite_weights_block(text, agent.declared_weights(config)) == text


@pytest.mark.skipif(not BRAIN_COMM.is_dir(), reason="brain-comm checkout not next to unidroid-cli")
def test_rewritten_agent_yaml_passes_brain_comm_check(tmp_path: Path):
    pytest.importorskip("numpy")
    pytest.importorskip("msgpack")
    sys.path.insert(0, str(BRAIN_COMM))
    try:
        from brain_comm.check import check_submission
        from brain_comm.yaml_min import load_yaml
    finally:
        sys.path.remove(str(BRAIN_COMM))
    root = make_submission(tmp_path / "sub")
    for junk in ("weights/params/._CHECKPOINT_METADATA.swp", "weights/.DS_Store"):
        (root / junk).unlink()  # brain-comm refuses every hidden file; the CLI leaves these out of the upload
    text, _ = agent.read_agent(root)
    local = agent.hash_weights(root)
    new = agent.rewrite_weights_block(text, {p: w.sha256 for p, w in local.items()})
    (root / "agent.yaml").write_text(new)
    assert load_yaml(new) == agent.load_yaml(new)
    check_submission(root)


@pytest.mark.skipif(not BRAIN_COMM.is_dir(), reason="brain-comm checkout not next to unidroid-cli")
def test_yaml_reader_matches_brain_comm(tmp_path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("yaml_min", BRAIN_COMM / "brain_comm" / "yaml_min.py")
    yaml_min = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(yaml_min)
    root = make_submission(tmp_path / "sub")
    text, _ = agent.read_agent(root)
    new = agent.rewrite_weights_block(text, {p: w.sha256 for p, w in agent.hash_weights(root).items()})
    assert yaml_min.load_yaml(new) == agent.load_yaml(new)
    assert yaml_min.load_yaml(AGENT_YAML) == agent.load_yaml(AGENT_YAML)


def test_check_reports_layout_and_bundle_problems(tmp_path: Path):
    root = make_submission(tmp_path / "sub")
    (root / "brain" / ".env").write_text("KEY=1")
    (root / "weights" / "params" / ".hidden").write_text("x")
    report = agent.check(root)
    text = "\n".join(report.problems)
    assert "brain/.env: dot files are not allowed in the bundle" in text
    assert "weights/params/.hidden: dot files are not allowed" in text
    assert ".gitignore" in report.skipped
    names = [n for n, _ in report.bundle]
    assert names == ["agent.yaml", "brain/policy.py", "train/README.md"]


def test_bundle_is_deterministic(tmp_path: Path):
    root = make_submission(tmp_path / "sub")
    files, problems, _ = agent.bundle_files(root)
    assert not problems
    first = agent.write_bundle(files, tmp_path / "a.zip")
    later = time.time() + 3600
    for _, path in files:
        os.utime(path, (later, later))
    second = agent.write_bundle(files, tmp_path / "b.zip")
    assert first == second
    expected = protocol.bundle_zip({n: p.read_bytes() for n, p in files})
    assert hashlib.sha256(expected).hexdigest() == first[0]
    with zipfile.ZipFile(tmp_path / "a.zip") as zf:
        assert all(i.compress_type == zipfile.ZIP_STORED and i.date_time == (1980, 1, 1, 0, 0, 0)
                   for i in zf.infolist())


def test_all_digit_digest_is_quoted():
    text = agent.rewrite_weights_block("entry: a:B\n", {"x": "1" * 64})
    assert agent.load_yaml(text)["weights"]["x"] == "1" * 64
