"""BenchHub client: cached downloads (sha256-verified), multipart uploads and Nepher EnvHub links."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

import yaml

from .http import Api, raw_client

MANIFEST = "manifest.yaml"
REQUIRED_KEYS = ("id", "name", "version", "category", "model_families", "format", "description")


class BenchError(Exception):
    pass


def parse_ref(ref: str) -> tuple[str, str]:
    bench_id, _, version = ref.partition("@")
    return bench_id, version or "latest"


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


def cached(cache_dir: Path, bench_id: str, version: str) -> Path | None:
    meta = cache_dir / bench_id / version / "meta.json"
    return meta.parent if meta.is_file() else None


def download(api: Api, ref: str, cache_dir: Path, force: bool = False) -> Path:
    """Download and extract a bundle; returns the extracted directory."""
    bench_id, version = parse_ref(ref)
    info = api.get(f"/v1/benchmarks/{bench_id}/versions/{version}/download")
    target = cache_dir / bench_id / info["version"]
    meta_path = target / "meta.json"
    if not force and meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("sha256") == info["sha256"] and (target / "bundle").is_dir():
            return target / "bundle"
    target.mkdir(parents=True, exist_ok=True)
    tmp = target / "bundle.zip.part"
    digest = hashlib.sha256()
    with raw_client() as client, client.stream("GET", info["url"]) as resp:
        if resp.status_code >= 400:
            raise BenchError(f"download failed with HTTP {resp.status_code}")
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(8 << 20):
                digest.update(chunk)
                fh.write(chunk)
    if digest.hexdigest() != info["sha256"]:
        tmp.unlink(missing_ok=True)
        raise BenchError("sha256 mismatch: the downloaded bundle is corrupted")
    archive = target / "bundle.zip"
    tmp.replace(archive)
    shutil.rmtree(target / "bundle", ignore_errors=True)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(target / "bundle")
    meta = {k: info[k] for k in ("benchmark_id", "version", "sha256", "size_bytes")}
    meta["source"] = info.get("source", "hosted")
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return target / "bundle"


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


def link(api: Api, env_id: str, manifest_path: Path, visibility: str) -> dict:
    """Register a Nepher EnvHub environment as a BenchHub version. The server pins its current bundle sha256."""
    return api.post("/v1/benchmarks/links", json={
        "manifest": read_manifest_file(manifest_path), "envhub_env_id": env_id, "visibility": visibility})


def make_zip(folder: Path, out: Path, thumbnail: Path | None = None) -> None:
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(folder).as_posix())
        if thumbnail:
            zf.write(thumbnail, f"thumbnail{thumbnail.suffix.lower()}")


def upload(api: Api, folder: Path, visibility: str, thumbnail: Path | None = None,
           progress=lambda done, total: None) -> dict:
    manifest = read_manifest(folder)
    if thumbnail:
        manifest["thumbnail"] = f"thumbnail{thumbnail.suffix.lower()}"
    with tempfile.TemporaryDirectory() as tmpdir:
        archive = Path(tmpdir) / "bundle.zip"
        make_zip(folder, archive, thumbnail)
        size = archive.stat().st_size
        info = api.post("/v1/benchmarks/uploads", json={
            "manifest": manifest, "sha256": _sha256_file(archive), "size_bytes": size, "visibility": visibility})
        part_size = info["part_size"]
        parts = []
        with archive.open("rb") as fh, raw_client() as client:
            for part in info["parts"]:
                fh.seek((part["part_number"] - 1) * part_size)
                resp = client.put(part["url"], content=fh.read(part_size))
                if resp.status_code >= 400:
                    raise BenchError(f"upload of part {part['part_number']} failed: HTTP {resp.status_code}")
                parts.append({"part_number": part["part_number"], "etag": resp.headers.get("ETag", "").strip('"')})
                progress(len(parts), len(info["parts"]))
        return api.post(f"/v1/benchmarks/uploads/{info['version_id']}/complete", json={"parts": parts})


def cache_entries(cache_dir: Path) -> list[dict]:
    out = []
    for meta in sorted(cache_dir.glob("*/*/meta.json")):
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
