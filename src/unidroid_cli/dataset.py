"""Dataset client: resumable, sha256-verified downloads, resumable multipart uploads, and media uploads."""

from __future__ import annotations

import hashlib
import json
import tarfile
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

import httpx

from . import uploads
from .safe_extract import UnsafeArchive, safe_extract
from .http import Api, ApiError, raw_client

FORMATS = {".tar.gz": "tar.gz", ".tgz": "tar.gz", ".tar": "tar", ".zip": "zip"}
CHUNK = 8 << 20
NET_CHUNK = 256 << 10  # small enough that the progress bar moves smoothly, even on a slow link
Phase = Callable[[str], None]
IMAGE_MAX_BYTES = 20 * 1024 * 1024
VIDEO_MAX_BYTES = 100 * 1024 * 1024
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


def price_to_micro_usd(text: str) -> int:
    """A price typed by a person in dollars ("12.50" or "$12.50") to micro-dollars, whole cents only."""
    try:
        value = Decimal(str(text).strip().removeprefix("$"))
    except InvalidOperation:
        raise DatasetError(f"{text!r} is not a number of dollars") from None
    if not value.is_finite() or value < 0:
        raise DatasetError("the price must be zero or more dollars")
    if value != value.quantize(Decimal("0.01")):
        raise DatasetError("the price has more than 2 decimal places (cents)")
    return int(value * 1_000_000)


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

def _mint(api: Api, dataset_id: str, version: str | None = None) -> dict:
    try:
        return api.get(f"/v1/datasets/{dataset_id}/download", params={"version": version} if version else None)
    except ApiError as exc:
        if exc.status == 403 and exc.detail == "purchase required":
            raise DatasetError(f"purchase required: run `udcli dataset buy {dataset_id}` first") from None
        raise


def _hash_prefix(path: Path, digest, progress: Progress | None = None, total: int = 0) -> int:
    done = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return done


def _fetch(api: Api, dataset_id: str, info: dict, dest: Path, progress: Progress | None, attempts: int,
           on_phase: Phase | None = None, version: str | None = None) -> None:
    """Stream the archive into ``<name>.part``, resuming after a dropped connection or an earlier run."""
    part = dest.with_name(dest.name + ".part")
    total, digest, offset, failures = int(info["size_bytes"]), hashlib.sha256(), 0, 0
    if part.is_file() and part.stat().st_size <= total:
        if on_phase and part.stat().st_size:
            on_phase("checking the partial download")
        offset = _hash_prefix(part, digest, progress, total)
    else:
        part.unlink(missing_ok=True)
    if on_phase:
        on_phase("downloading")
    if progress:
        progress(offset, total)
    with raw_client() as client:
        while offset < total:
            before = offset
            try:
                with client.stream("GET", info["url"], headers={"Range": f"bytes={offset}-"} if offset else {}) as resp:
                    if resp.status_code in (401, 403):  # the link expired: ask for a new one
                        fresh = _mint(api, dataset_id, version)
                        if fresh["sha256"] != info["sha256"]:  # a new version came out meanwhile
                            raise DatasetError("a new version was published during the download; run the command again")
                        info = fresh
                    elif resp.status_code >= 400:
                        raise DatasetError(f"download failed with HTTP {resp.status_code}")
                    else:
                        if offset and resp.status_code != 206:  # the server ignored the range: start over
                            digest, offset = hashlib.sha256(), 0
                        with part.open("ab" if offset else "wb") as fh:
                            for chunk in resp.iter_bytes(NET_CHUNK):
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
             attempts: int = 5, on_phase: Phase | None = None, version: str | None = None) -> Path:
    """Download the archive into ``out_dir`` and return its path. An intact earlier copy is reused."""
    info = _mint(api, dataset_id, version)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / Path(info["filename"]).name
    if not force and dest.is_file() and dest.stat().st_size == info["size_bytes"]:
        if on_phase:
            on_phase("checking the existing copy")
        if sha256_file(dest, progress) == info["sha256"]:
            return dest
    _fetch(api, dataset_id, info, dest, progress, attempts, on_phase, version)
    return dest


def extract(archive: Path, target: Path) -> Path:
    """Unpack into ``target`` (created if needed), refusing anything that would land outside it."""
    try:
        if _wrapped_in(archive, target.name):  # it brings the folder along: do not put one inside the other
            safe_extract(archive, target.parent)
            return target
        return safe_extract(archive, target)
    except UnsafeArchive as exc:
        raise DatasetError(str(exc)) from None


def _wrapped_in(archive: Path, name: str) -> bool:
    """Whether everything in the archive lies in one folder called ``name``."""
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
    else:
        with tarfile.open(archive) as tar:
            names = tar.getnames()
    paths = [p for p in (PurePosixPath(n).parts for n in names) if p]
    return any(len(p) > 1 for p in paths) and all(p[0] == name and ".." not in p for p in paths)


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


def _resumable(api: Api, item: str, sha: str, size: int) -> dict | None:
    """The open upload of this very archive, if there is one: the stored parts and the part size."""
    try:
        status = api.get(item)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise
    d = status.get("dataset", status)  # a new version answers with its own fields
    if d["status"] == "uploading" and d["sha256"] == sha and d["size_bytes"] == size:
        return status
    return None


def upload(api: Api, archive: Path, meta: dict, *, sha256: str | None = None, jobs: int = 4, attempts: int = 5,
           progress: Progress | None = None, on_resume: Callable[[int, int], None] | None = None,
           version_of: str | None = None) -> dict:
    """Upload one archive. Running it again after an interruption continues with the parts still missing.

    With ``version_of``, the id of a listing, the archive becomes a new version of it and ``meta`` holds ``version``
    and ``note``.

    ``meta`` holds the catalog fields (id, name, license, price, ...). Memory use is about
    ``jobs`` times the part size (128 MB by default).
    """
    size = archive.stat().st_size
    sha = sha256 or sha256_file(archive)
    base = f"/v1/admin/datasets/{version_of}/versions" if version_of else "/v1/datasets/uploads"
    item = f"{base}/{meta['version'] if version_of else meta['id']}"
    body = {**meta, "format": detect_format(archive), "sha256": sha, "size_bytes": size}
    status = _resumable(api, item, sha, size)
    stored: dict[int, str] = {}
    if status is not None:
        part_size, count = status["part_size"], status["part_count"]
        stored = {p["part_number"]: p["etag"] for p in status["uploaded_parts"]}
        todo = [n for n in range(1, count + 1) if n not in stored]
        urls = {p["part_number"]: p["url"] for p in api.post(
            f"{item}/parts", json={"part_numbers": todo})["parts"]} if todo else {}
        if on_resume:
            on_resume(len(stored), count)
    else:
        info = api.post(base, json=body)
        part_size, count = info["part_size"], info["part_count"]
        urls = {p["part_number"]: p["url"] for p in info["parts"]}
        todo = list(range(1, count + 1))

    def refresh(number: int) -> str:
        return api.post(f"{item}/parts", json={"part_numbers": [number]})["parts"][0]["url"]

    try:
        parts = uploads.upload_parts(archive, part_size, urls, stored=stored, jobs=jobs, attempts=attempts,
                                     refresh=refresh, progress=progress)
    except uploads.PartUploadError as exc:
        raise DatasetError(f"{exc}; run the command again to resume") from None
    return api.post(f"{item}/complete", json={"parts": parts})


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
