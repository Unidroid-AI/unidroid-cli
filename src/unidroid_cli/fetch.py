"""Fast, resumable download of one file from a presigned URL.

The file is split into parts that are fetched in parallel with ``Range`` requests, straight into a
preallocated ``<name>.part`` file. Each part retries with backoff and continues from the byte it reached; a
``<name>.state`` sidecar records finished parts, so running the command again resumes. An expired URL is
replaced through ``refresh``. A server that ignores ``Range`` (a proxy, local storage) is handled by a
single-stream fallback. The sha256 is checked before the file is moved into place.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from .http import raw_client

PART_SIZE = 16 << 20
READ_SIZE = 1 << 20
TIMEOUT = httpx.Timeout(connect=15, read=20, write=60, pool=120)  # a stalled connection fails fast and retries
Progress = Callable[[int, int], None]


class FetchError(Exception):
    pass


class _NoRange(Exception):
    """The server answered a Range request with the whole body."""


class _Stop(Exception):
    pass


class _Url:
    """The current download URL, shared by all workers; ``renew`` asks for a new one once per expiry."""

    def __init__(self, info: dict, refresh: Callable[[], dict]) -> None:
        self.url, self.gen, self._refresh, self._lock = info["url"], 0, refresh, threading.Lock()

    def get(self) -> tuple[str, int]:
        with self._lock:
            return self.url, self.gen

    def renew(self, gen: int) -> None:
        with self._lock:
            if gen == self.gen:
                self.url = self._refresh()["url"]
                self.gen += 1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pause(failures: int) -> None:
    time.sleep(min(2 ** failures, 20))


class _Job:
    def __init__(self, url: _Url, part: Path, state: Path, info: dict, progress: Progress | None,
                 jobs: int, attempts: int, part_size: int) -> None:
        self.url, self.part, self.state, self.info = url, part, state, info
        self.total, self.attempts, self.part_size, self.jobs = int(info["size_bytes"]), attempts, part_size, jobs
        self.progress, self.lock, self.stop = progress, threading.Lock(), threading.Event()
        self.done: set[int] = set()
        self.received = 0

    # state ---------------------------------------------------------------------------------------------
    def load_state(self) -> None:
        try:
            saved = json.loads(self.state.read_text(encoding="utf-8"))
            ok = (saved["sha256"] == self.info["sha256"] and saved["size"] == self.total
                  and saved["part_size"] == self.part_size and self.part.stat().st_size == self.total)
        except (OSError, ValueError, KeyError, TypeError):
            ok = False
        if ok:
            self.done = {int(i) for i in saved["done"]}
        else:
            self.reset()
        self.received = sum(self.length(i) for i in self.done)

    def reset(self) -> None:
        self.done = set()
        self.state.unlink(missing_ok=True)
        with self.part.open("wb") as fh:
            fh.truncate(self.total)

    def save_state(self) -> None:
        tmp = self.state.with_name(self.state.name + ".tmp")
        tmp.write_text(json.dumps({"sha256": self.info["sha256"], "size": self.total, "part_size": self.part_size,
                                   "done": sorted(self.done)}), encoding="utf-8")
        tmp.replace(self.state)

    # parts ---------------------------------------------------------------------------------------------
    def count(self) -> int:
        return -(-self.total // self.part_size)

    def length(self, index: int) -> int:
        return min(self.part_size, self.total - index * self.part_size)

    def advance(self, n: int) -> None:
        with self.lock:
            self.received += n
            if self.progress:
                self.progress(self.received, self.total)

    def get_part(self, client: httpx.Client, index: int) -> None:
        start = index * self.part_size
        end = start + self.length(index) - 1
        pos, failures = start, 0
        with self.part.open("r+b") as fh:
            while pos <= end:
                if self.stop.is_set():
                    raise _Stop
                before = pos
                url, gen = self.url.get()
                try:
                    with client.stream("GET", url, headers={"Range": f"bytes={pos}-{end}"}) as resp:
                        if resp.status_code in (401, 403):  # the link expired: ask for a new one
                            self.url.renew(gen)
                        elif resp.status_code == 200:
                            raise _NoRange
                        elif resp.status_code != 206:
                            if resp.status_code < 500 and resp.status_code != 429:
                                raise FetchError(f"download failed with HTTP {resp.status_code}")
                        else:
                            fh.seek(pos)
                            for chunk in resp.iter_bytes(READ_SIZE):
                                chunk = chunk[:end + 1 - pos]
                                fh.write(chunk)
                                pos += len(chunk)
                                self.advance(len(chunk))
                                if self.stop.is_set():
                                    raise _Stop
                except httpx.HTTPError:
                    pass  # no progress below counts as a failure
                except OSError as exc:
                    raise FetchError(f"cannot write {self.part}: {exc}") from None
                if pos == before:
                    failures += 1
                    if failures >= self.attempts:
                        raise FetchError(f"download stalled at byte {pos} of {self.total}; "
                                         "run the command again to resume")
                    _pause(failures)
                else:
                    failures = 0
        with self.lock:
            self.done.add(index)
            self.save_state()

    def run_parallel(self) -> None:
        todo = [i for i in range(self.count()) if i not in self.done]
        if not todo:
            return
        with raw_client(TIMEOUT) as client, ThreadPoolExecutor(max_workers=max(1, min(self.jobs, len(todo)))) as pool:
            futures = [pool.submit(self.get_part, client, i) for i in todo]
            try:
                for future in futures:
                    future.result()
            except BaseException:
                self.stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
                raise

    # single stream -------------------------------------------------------------------------------------
    def run_single(self) -> None:
        """For servers without Range support: one stream, restarted from zero when the server cannot resume."""
        self.state.unlink(missing_ok=True)
        self.received = 0
        offset, failures = 0, 0
        with raw_client(TIMEOUT) as client:
            while offset < self.total:
                before = offset
                url, gen = self.url.get()
                try:
                    with client.stream("GET", url, headers={"Range": f"bytes={offset}-"} if offset else {}) as resp:
                        if resp.status_code in (401, 403):
                            self.url.renew(gen)
                        elif resp.status_code >= 400:
                            if resp.status_code < 500 and resp.status_code != 429:
                                raise FetchError(f"download failed with HTTP {resp.status_code}")
                        else:
                            if offset and resp.status_code != 206:
                                offset = 0
                                self.received = 0
                            with self.part.open("r+b") as fh:
                                fh.seek(offset)
                                for chunk in resp.iter_bytes(READ_SIZE):
                                    chunk = chunk[:self.total - offset]
                                    fh.write(chunk)
                                    offset += len(chunk)
                                    self.advance(len(chunk))
                except httpx.HTTPError:
                    pass
                except OSError as exc:
                    raise FetchError(f"cannot write {self.part}: {exc}") from None
                if offset == before:
                    failures += 1
                    if failures >= self.attempts:
                        raise FetchError(f"download stalled at byte {offset} of {self.total}; "
                                         "run the command again")
                    _pause(failures)
                else:
                    failures = 0


def fetch(refresh: Callable[[], dict], info: dict, dest: Path, *, jobs: int = 12, attempts: int = 6,
          part_size: int = PART_SIZE, progress: Progress | None = None) -> Path:
    """Download ``info["url"]`` to ``dest`` (``info`` also has ``sha256`` and ``size_bytes``).

    ``refresh()`` returns a new ``info`` when the URL has expired. Returns ``dest`` after the hash matched."""
    part = dest.with_name(dest.name + ".part")
    job = _Job(_Url(info, refresh), part, dest.with_name(dest.name + ".state"), info, progress, jobs, attempts,
               part_size)
    dest.parent.mkdir(parents=True, exist_ok=True)
    job.load_state()
    if progress:
        progress(job.received, job.total)
    try:
        try:
            job.run_parallel()
        except _NoRange:
            job.reset()
            job.run_single()
    except FetchError:
        raise
    except _Stop:
        raise FetchError("download stopped") from None
    job.state.unlink(missing_ok=True)
    if _sha256_file(part) != info["sha256"]:
        part.unlink(missing_ok=True)
        raise FetchError("sha256 mismatch: the downloaded bundle is corrupted; run the command again")
    part.replace(dest)
    return dest
