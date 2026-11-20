"""Dataset client: resumable, sha256-verified downloads, resumable multipart uploads, and media uploads."""

from __future__ import annotations

import hashlib
import json
import tarfile
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fnmatch import fnmatch
from pathlib import Path

import httpx

from .http import Api, ApiError, raw_client

TAO = 1_000_000_000
FORMATS = {".tar.gz": "tar.gz", ".tgz": "tar.gz", ".tar": "tar", ".zip": "zip"}
CHUNK = 8 << 20
IMAGE_MAX_BYTES = 5 * 1024 * 1024
VIDEO_MAX_BYTES = 50 * 1024 * 1024
JUNK_NAMES = (".DS_Store", "Thumbs.db", "*.swp", "*.swo", "*~")
JUNK_DIRS = {".cache", ".git", "__pycache__"}
STAGING_PREFIX = ".udcli-upload-"
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
Progress = Callable[[int, int], None]


class DatasetError(Exception):
    pass


@dataclass(frozen=True)
class PreparedArchive:
    path: Path
    sha256: str | None = None
    reused_staged: bool = False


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


# ---------------------------------------------------------------- archive & upload

def detect_format(path: Path) -> str:
    name = path.name.lower()
    for suffix, fmt in FORMATS.items():
        if name.endswith(suffix):
            return fmt
    raise DatasetError(f"{path.name}: expected a folder or a .zip, .tar or .tar.gz archive")


def _is_junk(rel_parts: tuple[str, ...]) -> bool:
    if any(part in JUNK_DIRS or part.startswith(STAGING_PREFIX) for part in rel_parts):
        return True
    name = rel_parts[-1]
    return any(fnmatch(name, pat) for pat in JUNK_NAMES)


def iter_dataset_files(folder: Path, exclude: set[Path] | None = None) -> list[Path]:
    """Sorted files inside ``folder``, skipping OS/editor/VCS junk and any explicit exclusions."""
    excluded = {p.resolve() for p in (exclude or set())}
    files: list[Path] = []
    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(folder).parts
        if _is_junk(rel_parts):
            continue
        if excluded and path.resolve() in excluded:
            continue
        files.append(path)
    return sorted(files, key=lambda p: p.relative_to(folder).as_posix())


class _HashingStreamWriter:
    """Non-seekable sequential writer that computes SHA-256 while ZipFile writes the archive once."""

    def __init__(self, fh):
        self._fh = fh
        self._pos = 0
        self.digest = hashlib.sha256()

    def write(self, data: bytes | memoryview) -> int:
        raw = bytes(data)
        n = self._fh.write(raw)
        self.digest.update(raw[:n])
        self._pos += n
        return n

    def tell(self) -> int:
        return self._pos

    def flush(self) -> None:
        self._fh.flush()

    def seekable(self) -> bool:
        return False


def build_archive(folder: Path, out: Path, progress: Callable[[int, int], None] | None = None,
                  *, exclude: set[Path] | None = None) -> str:
    """Zip a folder deterministically without recompressing it, returning its SHA-256 computed in one pass."""
    files = iter_dataset_files(folder, exclude=exclude)
    if not files:
        raise DatasetError(f"{folder} contains no files")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as raw_fh:
        writer = _HashingStreamWriter(raw_fh)
        with zipfile.ZipFile(writer, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:  # type: ignore[arg-type]
            for i, path in enumerate(files, 1):
                rel = path.relative_to(folder).as_posix()
                size = path.stat().st_size
                zinfo = zipfile.ZipInfo(filename=rel, date_time=FIXED_ZIP_TIME)
                zinfo.compress_type = zipfile.ZIP_STORED
                zinfo.external_attr = 0o644 << 16
                with path.open("rb") as src, zf.open(zinfo, "w", force_zip64=size >= 0xFFFFFFFF) as dst:
                    for chunk in iter(lambda: src.read(CHUNK), b""):
                        dst.write(chunk)
                if progress:
                    progress(i, len(files))
        writer.flush()
    return writer.digest.hexdigest()


def _folder_fingerprint(folder: Path, files: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        st = path.stat()
        digest.update(f"{path.relative_to(folder).as_posix()}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return digest.hexdigest()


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


def upload(api: Api, archive: Path, meta: dict, *, sha256: str | None = None, jobs: int = 4, attempts: int = 5,
           progress: Progress | None = None, on_resume: Callable[[int, int], None] | None = None) -> dict:
    """Upload one archive. Running it again after an interruption continues with the parts still missing.

    ``meta`` holds the catalog fields (id, name, license, price_rao, ...). Memory use is about
    ``jobs`` times the part size (128 MB by default).
    """
    size = archive.stat().st_size
    sha = sha256 or sha256_file(archive)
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
def archive_for(source: Path, progress: Callable[[int, int], None] | None = None, *,
                exclude: set[Path] | None = None) -> Iterator[Path]:
    """The archive to upload: the file itself, or a temporary zip of the folder (removed afterwards)."""
    if source.is_file():
        detect_format(source)
        yield source
        return
    if not source.is_dir():
        raise DatasetError(f"{source} not found")
    with tempfile.TemporaryDirectory(prefix="udcli-dataset-") as tmp:
        out = Path(tmp) / f"{source.resolve().name}.zip"
        build_archive(source, out, progress, exclude=exclude)
        yield out


@contextmanager
def prepared_archive(
    source: Path,
    dataset_id: str,
    *,
    work_dir: Path | None = None,
    exclude: set[Path] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> Iterator[PreparedArchive]:
    """Prepare an archive with single-pass SHA-256 and resumable staging on interruptions.

    When ``source`` is a directory, the ZIP is staged next to the folder (or in ``work_dir``) rather than
    ``/tmp``. If the upload fails mid-way, the staged ZIP and its SHA-256 sidecar are kept so re-running the
    command resumes immediately without re-zipping or re-hashing; on success, both are deleted.
    """
    if source.is_file():
        detect_format(source)
        yield PreparedArchive(path=source, sha256=None, reused_staged=False)
        return
    if not source.is_dir():
        raise DatasetError(f"{source} not found")

    files = iter_dataset_files(source, exclude=exclude)
    if not files:
        raise DatasetError(f"{source} contains no files")
    fingerprint = _folder_fingerprint(source, files)

    stage_root = (work_dir or source.resolve().parent)
    stage_root.mkdir(parents=True, exist_ok=True)
    zip_path = stage_root / f"{STAGING_PREFIX}{dataset_id}.zip"
    meta_path = stage_root / f"{STAGING_PREFIX}{dataset_id}.json"

    reused = False
    sha: str | None = None
    if zip_path.is_file() and meta_path.is_file():
        try:
            saved = json.loads(meta_path.read_text(encoding="utf-8"))
            st = zip_path.stat()
            if (saved.get("fingerprint") == fingerprint
                    and saved.get("size_bytes") == st.st_size
                    and saved.get("mtime_ns") == st.st_mtime_ns
                    and isinstance(saved.get("sha256"), str)
                    and len(saved["sha256"]) == 64):
                sha = saved["sha256"]
                reused = True
        except (OSError, ValueError, TypeError):
            reused = False

    if not reused:
        part_zip = stage_root / f"{STAGING_PREFIX}{dataset_id}.zip.tmp"
        try:
            sha = build_archive(source, part_zip, progress, exclude=exclude)
            part_zip.replace(zip_path)
            st = zip_path.stat()
            meta_path.write_text(
                json.dumps({"fingerprint": fingerprint, "sha256": sha,
                            "size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns}),
                encoding="utf-8",
            )
        except BaseException:
            part_zip.unlink(missing_ok=True)
            raise

    yield PreparedArchive(path=zip_path, sha256=sha, reused_staged=reused)
    # Reached only when the caller's upload succeeded without raising: clean up the staged archive.
    zip_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


# ---------------------------------------------------------------- preview media (thumbnail & short video clip)

def detect_media_type(kind: str, path: Path) -> str:
    """Validate file existence, size cap and magic bytes for ``cover`` or ``video``; return Content-Type."""
    label = "thumbnail" if kind == "cover" else "preview video"
    if not path.is_file():
        raise DatasetError(f"{label} not found: {path}")
    size = path.stat().st_size
    if size == 0:
        raise DatasetError(f"{label} is empty: {path}")
    limit = VIDEO_MAX_BYTES if kind == "video" else IMAGE_MAX_BYTES
    if size > limit:
        raise DatasetError(f"{label} {path.name} is {human_size(size)}; maximum is {limit // (1024 * 1024)} MB")
    with path.open("rb") as fh:
        head = fh.read(16)
    if kind == "cover":
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if head.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return "image/webp"
        raise DatasetError(f"{path.name}: thumbnail must be a PNG, JPEG or WebP image")
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    raise DatasetError(f"{path.name}: preview video must be an MP4 or WebM clip")


def upload_media(api: Api, dataset_id: str, kind: str, path: Path) -> dict:
    content_type = detect_media_type(kind, path)
    return api.put(f"/v1/datasets/{dataset_id}/media/{kind}", content=path.read_bytes(),
                   headers={"Content-Type": content_type})


def delete_media(api: Api, dataset_id: str, kind: str) -> dict:
    return api.delete(f"/v1/datasets/{dataset_id}/media/{kind}")
