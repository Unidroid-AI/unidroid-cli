import json
import zipfile
from pathlib import Path

import pytest

from unidroid_cli import bench, checks
from unidroid_cli.cli import docker_command


def test_checks_rules():
    files = [("config.json", 10), ("model.safetensors", 100), ("extra.pkl", 5)]
    rules = {"required_files": ["config.json", "*.safetensors"], "config_required_keys": ["type"],
             "max_total_bytes": 50}
    problems = checks.check(files, rules, {"other": 1})
    assert any("extra.pkl" in p for p in problems)
    assert any("exceeds" in p for p in problems)
    assert any("type" in p for p in problems)
    assert checks.check([("config.json", 1), ("w.safetensors", 1)], {"required_files": ["*.safetensors"]}, {}) == []
    assert checks.check([], None, None) == ["missing required file matching 'config.json'"]


def test_challenge_rules_follow_the_brain():
    files = [("config.json", 1), ("src/Policy.PY", 1), ("w/model.PKL", 1)]
    strict = checks.check(files, checks.challenge_rules({"brain": {"submission_code": False}}), None)
    assert any("src/Policy.PY" in p for p in strict) and any("w/model.PKL" in p for p in strict)
    lenient = checks.check(files, checks.challenge_rules({"brain": {"submission_code": True}}), None)
    assert len(lenient) == 1 and "w/model.PKL" in lenient[0]


def test_local_files_skip_git(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("x")
    (tmp_path / "config.json").write_text("{}")
    assert checks.local_files(tmp_path) == [("config.json", 2)]


def test_manifest_and_zip(tmp_path: Path):
    folder = tmp_path / "b"
    (folder / "scenes").mkdir(parents=True)
    with pytest.raises(bench.BenchError):
        bench.read_manifest(folder)
    (folder / "manifest.yaml").write_text("id: x\nname: X\n")
    with pytest.raises(bench.BenchError, match="missing"):
        bench.read_manifest(folder)
    (folder / "manifest.yaml").write_text(
        "id: x\nname: X\ncategory: m\nformat: libero\n"
        "description: d\ncreated: 2026-01-01\n")
    (folder / "scenes" / "a.json").write_text("{}")
    m = bench.read_manifest(folder)
    assert m["created"] == "2026-01-01"
    thumb = tmp_path / "t.PNG"
    thumb.write_bytes(b"png")
    bench.make_zip(folder, tmp_path / "out.zip", thumb)
    with zipfile.ZipFile(tmp_path / "out.zip") as zf:
        assert sorted(zf.namelist()) == ["manifest.yaml", "scenes/a.json", "thumbnail.png"]


def test_cache(tmp_path: Path):
    d = tmp_path / "x"
    (d / "bundle").mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"benchmark_id": "x", "sha256": "s",
                                             "size_bytes": 1}))
    assert bench.cache_entries(tmp_path)[0]["benchmark_id"] == "x"
    assert bench.cache_clear(tmp_path, "x") == 1
    assert bench.cache_entries(tmp_path) == []


def test_source_label():
    assert bench.source_label({}) == "R2"
    assert bench.source_label({"source": {"kind": "hosted", "envhub_env_id": None}}) == "R2"
    assert bench.source_label({"source": {"kind": "envhub", "envhub_env_id": "ft-v13"}}) == "EnvHub ft-v13"
    assert bench.source_label({"source": {"kind": "envhub", "envhub_env_id": None}}) == "EnvHub"
    assert bench.source_label({"source": {"kind": "hosted", "envhub_env_id": "ft-v13"}}) == "R2 (copy of ft-v13)"


def test_manifest_file(tmp_path: Path):
    path = tmp_path / "bench.yaml"
    with pytest.raises(bench.BenchError, match="not found"):
        bench.read_manifest_file(path)
    path.write_text("id: x\nname: X\ncategory: m\nformat: isaac-eval\n"
                    "description: d\n")
    assert bench.read_manifest_file(path)["id"] == "x"
    (tmp_path / "manifest.yaml").write_text(path.read_text())
    assert bench.read_manifest_file(tmp_path)["id"] == "x"


def test_docker_command_is_sandboxed(tmp_path: Path):
    cmd = docker_command("img:1", tmp_path, {"b1": tmp_path}, tmp_path, tmp_path, "all")
    joined = " ".join(cmd)
    for flag in ("--network none", "--cap-drop ALL", "--read-only", ":/model:ro", ":/benchmark/b1:ro", "--gpus all"):
        assert flag in joined
    assert cmd[-1] == "img:1"


def test_split_stages_hide_targets_from_model(tmp_path: Path):
    run = tmp_path / "ev"
    model, bench_dir = tmp_path / "m", tmp_path / "b"
    predict = " ".join(docker_command("img", model, {"b1": bench_dir}, run / "out", run / "config", "", "predict"))
    assert ":/model:ro" in predict and ":/inputs:ro" in predict and "UNIDROID_STAGE=predict" in predict
    assert "/benchmark" not in predict and ":/out" not in predict
    score = " ".join(docker_command("img", model, {"b1": bench_dir}, run / "out", run / "config", "", "score"))
    assert ":/model" not in score and ":/predictions:ro" in score and ":/benchmark/b1:ro" in score
