import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner
from udbench import Cache, pack

from unidroid_cli import bench, checks, cli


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


def write_bundle(folder: Path, bench_id: str = "franka-s1", fmt: str = "isaac-eval") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.yaml").write_text(
        f"id: {bench_id}\nname: Franka\ncategory: manipulation\nformat: {fmt}\ndescription: d\n")
    (folder / "benchmark.yaml").write_text("version: 1\ntasks: []\n")
    return folder


@pytest.fixture()
def udcli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run a command the way ``main`` does. Returns the exit code and everything printed."""
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path / "home"))
    for name in ("UNIDROID_CACHE_DIR", "UNIDROID_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli.console, "width", 300)
    monkeypatch.setattr(cli.err, "width", 300)

    def run(*args: str) -> tuple[int, str]:
        result = CliRunner().invoke(cli.app, ["bench", *args])
        return result.exit_code, result.output + (str(result.exception) if result.exception else "")

    return run


def test_check_command(tmp_path: Path, udcli):
    folder = write_bundle(tmp_path / "b")
    code, out = udcli("check", str(folder))
    assert code == 0 and "franka-s1" in out and "isaac-eval" in out
    (folder / "benchmark.yaml").unlink()
    code, out = udcli("check", str(folder))
    assert code == 1 and "must contain benchmark.yaml next to manifest.yaml" in out


def test_package_errors_are_printed_without_a_traceback(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["udcli", "bench", "check", str(tmp_path)])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 1 and "manifest.yaml at the root" in " ".join(capsys.readouterr().err.split())


def test_link_local_then_clear_keeps_the_folder(tmp_path: Path, udcli):
    folder = write_bundle(tmp_path / "mine")
    assert udcli("link-local", str(folder))[0] == 0
    code, out = udcli("cache", "list")
    assert code == 0 and "franka-s1" in out and "linked" in out and str(folder) in out
    assert "1 bundles, 0.00 GB" in udcli("cache", "info")[1]
    assert udcli("verify") == (0, "")  # a linked folder has nothing to compare with
    assert "Removed 1" in udcli("cache", "clear", "franka-s1")[1]
    assert (folder / "manifest.yaml").is_file() and "Removed 0" in udcli("cache", "clear")[1]


def test_verify_and_clear(tmp_path: Path, udcli):
    for bench_id in ("one", "two"):
        archive = pack(write_bundle(tmp_path / bench_id, bench_id), tmp_path / f"{bench_id}.zip").path
        Cache().add(bench_id, archive)
    code, out = udcli("verify")
    assert code == 0 and "ok one" in out and "ok two" in out
    (Cache().root / "two/bundle/benchmark.yaml").write_text("edited: true\n")
    code, out = udcli("verify")
    assert code == 1 and "ok one" in out and "changed: benchmark.yaml" in out
    code, out = udcli("verify", "nope")
    assert code == 1 and "is not in" in out
    assert "2 bundles" in udcli("cache", "info")[1]
    assert "Removed 2" in udcli("cache", "clear")[1] and Cache().entries() == []


def test_cache_clear_cannot_leave_the_cache(tmp_path: Path, udcli):
    (tmp_path / "home").mkdir()
    (tmp_path / "precious").mkdir()
    code, out = udcli("cache", "clear", "../../precious")
    assert code == 1 and "invalid benchmark id" in out and (tmp_path / "precious").is_dir()


def test_source_label():
    assert bench.source_label({}) == "R2"
    assert bench.source_label({"source": {"kind": "hosted", "envhub_env_id": None}}) == "R2"
    assert bench.source_label({"source": {"kind": "envhub", "envhub_env_id": "ft-v13"}}) == "EnvHub ft-v13"
    assert bench.source_label({"source": {"kind": "envhub", "envhub_env_id": None}}) == "EnvHub"
    assert bench.source_label({"source": {"kind": "hosted", "envhub_env_id": "ft-v13"}}) == "R2 (copy of ft-v13)"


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
