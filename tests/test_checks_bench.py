import json
import zipfile
from pathlib import Path

import pytest

from unidroid_cli import bench, checks


def test_checks_rules():
    files = [("model.safetensors", 100), ("extra.pkl", 5)]
    rules = {"required_files": ["*.safetensors"], "max_total_bytes": 50}
    problems = checks.check(files, rules)
    assert any("extra.pkl" in p for p in problems)
    assert any("exceeds" in p for p in problems)
    assert checks.check([("w.safetensors", 1)], {"required_files": ["*.safetensors"]}) == []
    assert checks.check([], None) == []


def test_challenge_rules_follow_the_brain():
    files = [("config.json", 1), ("src/Policy.PY", 1), ("w/model.PKL", 1)]
    strict = checks.check(files, checks.challenge_rules({"brain": {"submission_code": False}}))
    assert any("src/Policy.PY" in p for p in strict) and any("w/model.PKL" in p for p in strict)
    lenient = checks.check(files, checks.challenge_rules({"brain": {"submission_code": True}}))
    assert len(lenient) == 1 and "w/model.PKL" in lenient[0]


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


def write_bundle(folder: Path, fmt: str, *files: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.yaml").write_text(
        f"id: franka-s1\nname: Franka\ncategory: manipulation\nformat: {fmt}\ndescription: d\n")
    for name in files:
        (folder / name).write_text("version: 1\ntasks: []\n")


def test_preflight_isaac_bundle_needs_benchmark_yaml(tmp_path: Path):
    write_bundle(tmp_path, "isaac-eval")
    assert "must contain benchmark.yaml next to manifest.yaml" in bench.preflight(tmp_path, bench.read_manifest(tmp_path))[0]
    (tmp_path / "benchmark.yaml").write_text("- a\n- b\n")
    assert bench.preflight(tmp_path, bench.read_manifest(tmp_path)) == ["benchmark.yaml must be a mapping"]
    (tmp_path / "benchmark.yaml").write_text("a: [\n")
    assert "not valid YAML" in bench.preflight(tmp_path, bench.read_manifest(tmp_path))[0]
    (tmp_path / "benchmark.yaml").write_bytes(b"\xff\xfe\x00bad")
    assert "not valid YAML" in bench.preflight(tmp_path, bench.read_manifest(tmp_path))[0]
    (tmp_path / "benchmark.yaml").write_text("version: 1\ntasks: []\n")
    assert bench.preflight(tmp_path, bench.read_manifest(tmp_path)) == []


def test_preflight_ignores_other_formats_and_matches_the_format_loosely(tmp_path: Path):
    write_bundle(tmp_path / "a", "libero")
    assert bench.check(tmp_path / "a")["format"] == "libero"
    write_bundle(tmp_path / "b", "ISAAC-Eval ")
    with pytest.raises(bench.BenchError, match="benchmark.yaml"):
        bench.check(tmp_path / "b")


def test_upload_fails_before_any_request_when_the_bundle_is_incomplete(tmp_path: Path):
    class NoApi:
        def post(self, *args, **kwargs):
            raise AssertionError("nothing may be sent")

    write_bundle(tmp_path, "isaac-eval")
    with pytest.raises(bench.BenchError, match="benchmark.yaml"):
        bench.upload(NoApi(), tmp_path, "private")


def test_bench_check_command(tmp_path: Path):
    from typer.testing import CliRunner

    from unidroid_cli.commands.bench import app

    runner = CliRunner()
    write_bundle(tmp_path, "isaac-eval", "benchmark.yaml")
    ok = runner.invoke(app, ["check", str(tmp_path)])
    assert ok.exit_code == 0 and "franka-s1" in ok.output and "isaac-eval" in ok.output
    (tmp_path / "benchmark.yaml").unlink()
    bad = runner.invoke(app, ["check", str(tmp_path)])
    assert bad.exit_code != 0 and isinstance(bad.exception, bench.BenchError)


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


def test_validator_unpack_rejects_symlink_and_compressed_entries(tmp_path: Path):
    import io
    from unidroid_cli.commands.validator import _unpack

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agent.yaml", b"a: 1\n")
    zpath = tmp_path / "compressed.zip"
    zpath.write_bytes(buf.getvalue())
    problems1 = _unpack(zpath, tmp_path / "out1", [("agent.yaml", "0" * 64, 5)])
    assert any("uncompressed" in p for p in problems1)

    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_STORED) as zf:
        zi = zipfile.ZipInfo("brain/link.py")
        zi.create_system = 3
        zi.external_attr = (0o120777 << 16)
        zf.writestr(zi, b"../secret")
    zpath2 = tmp_path / "symlink.zip"
    zpath2.write_bytes(buf2.getvalue())
    problems2 = _unpack(zpath2, tmp_path / "out2", [("brain/link.py", "0" * 64, 9)])
    assert any("symlink" in p for p in problems2)


def test_bench_download_unwraps_single_top_level_folder_and_deletes_archive(tmp_path: Path, monkeypatch):
    import hashlib
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("go2/manifest.yaml", "id: go2-v0\nname: Go2\ncategory: navigation\nformat: envhub\ndescription: d\n")
        zf.writestr("go2/benchmark.yaml", "version: 1\ntasks: []\n")
    blob = buf.getvalue()
    digest = hashlib.sha256(blob).hexdigest()
    calls = {"get": 0, "fetch": 0}

    class FakeApi:
        def get(self, path: str) -> dict:
            calls["get"] += 1
            return {
                "benchmark_id": "go2",
                "sha256": digest,
                "size_bytes": len(blob),
                "url": "https://files.test/go2.zip",
                "source": "envhub",
                "visibility": "public",
            }

    def fake_fetch(_refresh, _info, dest: Path, progress=None):
        calls["fetch"] += 1
        dest.write_bytes(blob)

    monkeypatch.setattr(bench.fetch, "fetch", fake_fetch)
    cache_root = tmp_path / "bench-cache"
    out = bench.download(FakeApi(), "go2", cache_root)
    assert out == cache_root / "go2" / "bundle"
    assert (out / "manifest.yaml").is_file()
    assert (out / "benchmark.yaml").is_file()
    assert not (cache_root / "go2" / "bundle.zip").exists()
    meta = json.loads((cache_root / "go2" / "meta.json").read_text(encoding="utf-8"))
    assert meta["visibility"] == "public" and meta["sha256"] == digest

    # Second call hits cache without fetching again
    out2 = bench.download(FakeApi(), "go2", cache_root)
    assert out2 == out and calls["fetch"] == 1

