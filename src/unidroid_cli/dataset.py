"""Dataset client: resumable, sha256-verified downloads and resumable multipart uploads of one archive."""

from __future__ import annotations

import hashlib
import tarfile
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .http import Api, ApiError, raw_client

TAO = 1_000_000_000
FORMATS = {".tar.gz": "tar.gz", ".tgz": "tar.gz", ".tar": "tar", ".zip": "zip"}
CHUNK = 8 << 20
Progress = Callable[[int, int], None]


class DatasetError(Exception):
    pass


def tao_to_rao(text: str) -> int:
    """Exact conversion of a TAO amount typed by a person ("0.25") to rao."""
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        raise DatasetError(f"{text!r} is not a number of TAO") from None
    if not value.is_finite() or value < 0:
        raise DatasetError("the price must be zero or more TAO")
    rao = value * TAO
    if rao != rao.to_integral_value():
        raise DatasetError("the price has more than 9 decimal places")
    return int(rao)


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1000
    return f"{n} B"


def sha256_file(path: Path, progress: Progress | None = None) -> str:
    digest, done, total = hashlib.sha256(), 0, path.stat().st_size
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return digest.hexdigest()


# ---------------------------------------------------------------- download

def _mint(api: Api, dataset_id: str) -> dict:
    try:
        return api.get(f"/v1/datasets/{dataset_id}/download")
    except ApiError as exc:
        if exc.status == 403 and exc.detail == "purchase required":
            raise DatasetError(f"purchase required: run `udcli dataset buy {dataset_id}` first") from None
        raise


def _hash_prefix(path: Path, digest) -> int:
    done = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
            done += len(chunk)
    return done


def _fetch(api: Api, dataset_id: str, info: dict, dest: Path, progress: Progress | None, attempts: int) -> None:
    """Stream the archive into ``<name>.part``, resuming after a dropped connection or an earlier run."""
    part = dest.with_name(dest.name + ".part")
    total, digest, offset, failures = int(info["size_bytes"]), hashlib.sha256(), 0, 0
    if part.is_file() and part.stat().st_size <= total:
        offset = _hash_prefix(part, digest)
    else:
        part.unlink(missing_ok=True)
    with raw_client() as client:
        while offset < total:
            before = offset
            try:
                with client.stream("GET", info["url"], headers={"Range": f"bytes={offset}-"} if offset else {}) as resp:
                    if resp.status_code in (401, 403):  # the link expired: ask for a new one
                        info = _mint(api, dataset_id)
                    elif resp.status_code >= 400:
                        raise DatasetError(f"download failed with HTTP {resp.status_code}")
                    else:
                        if offset and resp.status_code != 206:  # the server ignored the range: start over
                            digest, offset = hashlib.sha256(), 0
                        with part.open("ab" if offset else "wb") as fh:
                            for chunk in resp.iter_bytes(CHUNK):
                                fh.write(chunk)
                                digest.update(chunk)
                                offset += len(chunk)
                                if progress:
                                    progress(offset, total)
            except httpx.HTTPError:
                pass  # counted below: no progress means a failure
            except OSError as exc:
                raise DatasetError(f"cannot write {part}: {exc}") from None
            if offset == before:
                failures += 1
                if failures >= attempts:
                    raise DatasetError(f"download stalled at {human_size(offset)} of {human_size(total)}; "
                                       "run the command again to resume")
                time.sleep(min(2 ** failures, 20))
            else:
                failures = 0
    if offset != total or digest.hexdigest() != info["sha256"]:
        part.unlink(missing_ok=True)
        raise DatasetError("sha256 mismatch: the downloaded archive is corrupted; run the command again")
    part.replace(dest)


def download(api: Api, dataset_id: str, out_dir: Path, *, force: bool = False, progress: Progress | None = None,
             attempts: int = 5) -> Path:
    """Download the archive into ``out_dir`` and return its path. An intact earlier copy is reused."""
    info = _mint(api, dataset_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / Path(info["filename"]).name
    if not force and dest.is_file() and dest.stat().st_size == info["size_bytes"] \
            and sha256_file(dest) == info["sha256"]:
        return dest
    _fetch(api, dataset_id, info, dest, progress, attempts)
    return dest


def _safe_tar_members(tar: tarfile.TarFile, target: Path):
    root = target.resolve()
    for member in tar.getmembers():
        if not (member.isfile() or member.isdir()):  # links and devices can point outside the folder
            raise DatasetError(f"refusing to extract {member.name!r}: only files and folders are allowed")
        dest = (target / member.name).resolve()
        if dest != root and root not in dest.parents:
            raise DatasetError(f"refusing to extract {member.name!r}: it points outside the target folder")
        yield member


def extract(archive: Path, target: Path) -> Path:
    """Unpack into ``target`` (created if needed), refusing anything that would land outside it."""
    target.mkdir(parents=True, exist_ok=True)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(target)  # strips absolute paths and ".."
    else:
        with tarfile.open(archive) as tar:
            # members are checked above; the "data" filter (where available) also drops special files and modes
            extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            tar.extractall(target, members=_safe_tar_members(tar, target), **extra)  # noqa: S202
    return target


# ---------------------------------------------------------------- upload

def detect_format(path: Path) -> str:
    name = path.name.lower()
    for suffix, fmt in FORMATS.items():
        if name.endswith(suffix):
            return fmt
    raise DatasetError(f"{path.name}: expected a folder or a .zip, .tar or .tar.gz archive")


def build_archive(folder: Path, out: Path, progress: Callable[[int, int], None] | None = None) -> None:
    """Zip a folder without recompressing it: parquet and video are already compressed."""
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    if not files:
        raise DatasetError(f"{folder} contains no files")
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for i, path in enumerate(files, 1):
            zf.write(path, path.relative_to(folder).as_posix())
            if progress:
                progress(i, len(files))


def _put_part(api: Api, client: httpx.Client, dataset_id: str, path: Path, number: int, part_size: int, url: str,
              attempts: int) -> dict:
    with path.open("rb") as fh:
        fh.seek((number - 1) * part_size)
        body = fh.read(part_size)
    for attempt in range(1, attempts + 1):
        try:
            resp = client.put(url, content=body)
            if resp.status_code < 400:
                return {"part_number": number, "etag": resp.headers.get("ETag", "").strip('"')}
            failure = f"HTTP {resp.status_code}"
            if resp.status_code in (400, 401, 403):  # an expired URL: ask for a new one
                url = api.post(f"/v1/datasets/uploads/{dataset_id}/parts",
                               json={"part_numbers": [number]})["parts"][0]["url"]
        except httpx.HTTPError as exc:
            failure = type(exc).__name__
        if attempt == attempts:
            raise DatasetError(f"upload of part {number} failed ({failure}); run the command again to resume")
        time.sleep(min(2 ** attempt, 20))
    raise AssertionError("unreachable")


def _resumable(api: Api, dataset_id: str, sha: str, size: int) -> dict | None:
    """The open upload of this very archive, if there is one: the stored parts and the part size."""
    try:
        status = api.get(f"/v1/datasets/uploads/{dataset_id}")
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise
    d = status["dataset"]
    if d["status"] == "uploading" and d["sha256"] == sha and d["size_bytes"] == size:
        return status
    return None


def upload(api: Api, archive: Path, meta: dict, *, jobs: int = 4, attempts: int = 5,
           progress: Progress | None = None, on_resume: Callable[[int, int], None] | None = None) -> dict:
    """Upload one archive. Running it again after an interruption continues with the parts still missing.

    ``meta`` holds the catalog fields (id, name, license, price_rao, ...). Memory use is about
    ``jobs`` times the part size (128 MB by default).
    """
    size, sha = archive.stat().st_size, sha256_file(archive)
    dataset_id = meta["id"]
    body = {**meta, "format": detect_format(archive), "sha256": sha, "size_bytes": size}
    status = _resumable(api, dataset_id, sha, size)
    stored: dict[int, str] = {}
    if status is not None:
        part_size, count = status["part_size"], status["part_count"]
        stored = {p["part_number"]: p["etag"] for p in status["uploaded_parts"]}
        todo = [n for n in range(1, count + 1) if n not in stored]
        urls = {p["part_number"]: p["url"] for p in api.post(
            f"/v1/datasets/uploads/{dataset_id}/parts", json={"part_numbers": todo})["parts"]} if todo else {}
        if on_resume:
            on_resume(len(stored), count)
    else:
        info = api.post("/v1/datasets/uploads", json=body)
        part_size, count = info["part_size"], info["part_count"]
        urls = {p["part_number"]: p["url"] for p in info["parts"]}
        todo = list(range(1, count + 1))
    done, lock = len(stored), threading.Lock()
    if progress:
        progress(done, count)
    parts = [{"part_number": n, "etag": etag} for n, etag in stored.items()]
    if todo:
        with raw_client() as client, ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            futures = [pool.submit(_put_part, api, client, dataset_id, archive, n, part_size, urls[n], attempts)
                       for n in todo]
            try:
                for future in futures:
                    parts.append(future.result())
                    with lock:
                        done += 1
                        if progress:
                            progress(done, count)
            except BaseException:
                pool.shutdown(wait=True, cancel_futures=True)
                raise
    return api.post(f"/v1/datasets/uploads/{dataset_id}/complete", json={"parts": parts})


@contextmanager
def archive_for(source: Path, progress: Callable[[int, int], None] | None = None) -> Iterator[Path]:
    """The archive to upload: the file itself, or a temporary zip of the folder (removed afterwards)."""
    if source.is_file():
        detect_format(source)
        yield source
        return
    if not source.is_dir():
        raise DatasetError(f"{source} not found")
    with tempfile.TemporaryDirectory(prefix="udcli-dataset-") as tmp:
        out = Path(tmp) / f"{source.resolve().name}.zip"
        build_archive(source, out, progress)
        yield out
