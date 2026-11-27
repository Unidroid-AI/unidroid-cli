"""BenchHub client: cached downloads (sha256-verified), multipart uploads and Nepher EnvHub links."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

import yaml

from . import fetch, uploads
from .safe_extract import UnsafeArchive, safe_extract
from .http import Api

MANIFEST = "manifest.yaml"
BENCHMARK = "benchmark.yaml"
REQUIRED_KEYS = ("id", "name", "category", "format", "description")
# Formats isaac-eval runs the way it runs a Nepher EnvHub environment. Keep in step with ISAAC_FORMATS in
# unidroid_backend.services.bundle_check, which makes the same checks when the upload is verified.
ISAAC_FORMATS = frozenset({"isaac-eval"})


class BenchError(Exception):
    pass


def source_label(v: dict) -> str:
    """R2, EnvHub <env id>, or an R2 copy of an EnvHub environment. Hidden EnvHub ids are only sent to insiders."""
    source = v.get("source") or {"kind": "hosted"}
    env_id = source.get("envhub_env_id")
    if source.get("kind") == "envhub":
        return f"EnvHub {env_id}" if env_id else "EnvHub"
    return f"R2 (copy of {env_id})" if env_id else "R2"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _unwrap_bundle_root(extracted: Path) -> Path:
    """Return ``extracted`` when ``manifest.yaml`` is at its root, or its single top-level folder if wrapped."""
    if (extracted / MANIFEST).is_file():
        return extracted
    children = [p for p in extracted.iterdir() if p.is_dir() and p.name != "__MACOSX"]
    files = [p for p in extracted.iterdir() if p.is_file()]
    if not files and len(children) == 1 and (children[0] / MANIFEST).is_file():
        return children[0]
    return extracted


def download(api: Api, bench_id: str, cache_dir: Path, force: bool = False,
             progress: fetch.Progress | None = None) -> Path:
    """Download and extract a bundle; returns the extracted directory with ``manifest.yaml`` at its root.

    The file comes from a presigned URL with parallel, resumable range requests (see ``fetch``)."""
    path = f"/v1/benchmarks/{bench_id}/download"
    info = api.get(path)
    target = cache_dir / bench_id
    bundle_dir = target / "bundle"
    meta_path = target / "meta.json"
    if not force and meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        if meta.get("sha256") == info["sha256"] and bundle_dir.is_dir():
            return _unwrap_bundle_root(bundle_dir)
    target.mkdir(parents=True, exist_ok=True)
    archive = target / "bundle.zip"
    scratch = target / ".unpack"
    shutil.rmtree(scratch, ignore_errors=True)
    try:
        fetch.fetch(lambda: api.get(path), info, archive, progress=progress)
    except fetch.FetchError as exc:
        raise BenchError(str(exc)) from None
    try:
        safe_extract(archive, scratch)
        root = _unwrap_bundle_root(scratch)
        shutil.rmtree(bundle_dir, ignore_errors=True)
        shutil.move(str(root), str(bundle_dir))
    except UnsafeArchive as exc:
        raise BenchError(str(exc)) from None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        archive.unlink(missing_ok=True)
    meta = {k: info[k] for k in ("benchmark_id", "sha256", "size_bytes")}
    meta["source"] = info.get("source", "hosted")
    if info.get("visibility"):
        meta["visibility"] = info["visibility"]
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return bundle_dir


def read_manifest(folder: Path) -> dict:
    return read_manifest_file(folder / MANIFEST)


def read_manifest_file(path: Path) -> dict:
    if path.is_dir():
        path = path / MANIFEST
    if not path.is_file():
        raise BenchError(f"{path} not found")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise BenchError(f"{path.name} is missing: {', '.join(missing)}")
    return json.loads(json.dumps(data, default=str))


def link(api: Api, env_id: str, visibility: str) -> dict:
    """Register a Nepher EnvHub environment as a benchmark. The server reads its manifest.yaml and pins the sha256."""
    return api.post("/v1/benchmarks/links", json={"envhub_env_id": env_id, "visibility": visibility})


def make_zip(folder: Path, out: Path, thumbnail: Path | None = None) -> None:
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(folder).as_posix())
        if thumbnail:
            zf.write(thumbnail, f"thumbnail{thumbnail.suffix.lower()}")


def preflight(folder: Path, manifest: dict) -> list[str]:
    """What would make the server refuse this folder as a bundle, so it fails before anything is zipped or sent.

    An ``isaac-eval`` bundle is laid out like a Nepher EnvHub environment: ``benchmark.yaml`` sits next to
    ``manifest.yaml``. Other formats need nothing more than the manifest, which ``read_manifest`` has checked."""
    if str(manifest.get("format") or "").strip().lower() not in ISAAC_FORMATS:
        return []
    path = folder / BENCHMARK
    if not path.is_file():
        return [f"{manifest['format']} bundles must contain {BENCHMARK} next to {MANIFEST}"]
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
        return [f"{BENCHMARK} is not valid YAML: {str(exc)[:200]}"]
    return [] if isinstance(data, dict) else [f"{BENCHMARK} must be a mapping"]


def check(folder: Path) -> dict:
    """Read the folder's manifest and run ``preflight``. Returns the manifest, raises ``BenchError`` on a problem."""
    manifest = read_manifest(folder)
    problems = preflight(folder, manifest)
    if problems:
        raise BenchError("; ".join(problems))
    return manifest


def upload(api: Api, folder: Path, visibility: str, thumbnail: Path | None = None,
           progress=lambda done, total: None) -> dict:
    manifest = check(folder)
    if thumbnail:
        manifest["thumbnail"] = f"thumbnail{thumbnail.suffix.lower()}"
    with tempfile.TemporaryDirectory() as tmpdir:
        archive = Path(tmpdir) / "bundle.zip"
        make_zip(folder, archive, thumbnail)
        size = archive.stat().st_size
        info = api.post("/v1/benchmarks/uploads", json={
            "manifest": manifest, "sha256": _sha256_file(archive), "size_bytes": size, "visibility": visibility})
        try:
            parts = uploads.upload_parts(archive, info["part_size"], {p["part_number"]: p["url"] for p in info["parts"]},
                                         progress=progress)
        except uploads.PartUploadError as exc:
            raise BenchError(str(exc)) from None
        return api.post(f"/v1/benchmarks/uploads/{info['benchmark_id']}/complete", json={"parts": parts})


def cache_entries(cache_dir: Path) -> list[dict]:
    out = []
    for meta in sorted(cache_dir.glob("*/meta.json")):
        data = json.loads(meta.read_text(encoding="utf-8"))
        size = sum(p.stat().st_size for p in meta.parent.rglob("*") if p.is_file())
        out.append({**data, "path": str(meta.parent / "bundle"), "disk_bytes": size})
    return out


def cache_clear(cache_dir: Path, bench_id: str | None = None) -> int:
    targets = [cache_dir / bench_id] if bench_id else [p for p in cache_dir.glob("*") if p.is_dir()]
    removed = 0
    for target in targets:
        if target.exists():
            shutil.rmtree(target)
            removed += 1
    return removed
