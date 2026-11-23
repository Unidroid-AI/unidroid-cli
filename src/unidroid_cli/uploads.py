"""Multipart upload of one file to presigned URLs: parallel parts, retries, and parts that are already stored."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from .http import raw_client

Progress = Callable[[int, int], None]


class PartUploadError(Exception):
    def __init__(self, part: int, failure: str):
        super().__init__(f"upload of part {part} failed ({failure})")
        self.part = part
        self.failure = failure


def _put_part(client: httpx.Client, path: Path, number: int, part_size: int, url: str, attempts: int,
              refresh: Callable[[int], str] | None) -> dict:
    with path.open("rb") as fh:
        fh.seek((number - 1) * part_size)
        body = fh.read(part_size)
    for attempt in range(1, attempts + 1):
        try:
            resp = client.put(url, content=body)
            if resp.status_code < 400:
                return {"part_number": number, "etag": resp.headers.get("ETag", "").strip('"')}
            failure = f"HTTP {resp.status_code}"
            if resp.status_code in (400, 401, 403) and refresh:  # an expired URL: ask for a new one
                url = refresh(number)
        except httpx.HTTPError as exc:
            failure = type(exc).__name__
        if attempt == attempts:
            raise PartUploadError(number, failure)
        time.sleep(min(2 ** attempt, 20))
    raise AssertionError("unreachable")


def upload_parts(path: Path, part_size: int, urls: Mapping[int, str], *, stored: Mapping[int, str] | None = None,
                 jobs: int = 4, attempts: int = 5, refresh: Callable[[int], str] | None = None,
                 progress: Progress | None = None, on_part: Callable[[dict], None] | None = None) -> list[dict]:
    """PUT every part in ``urls`` that is not in ``stored`` and return all parts, sorted, for the complete call.

    ``stored`` maps part number to ETag for parts the server already holds. ``refresh(number)`` returns a new
    URL when one has expired. ``on_part`` is called with each finished part, so a caller can save it.
    Memory use is about ``jobs`` times ``part_size``.
    """
    stored = dict(stored or {})
    numbers = sorted(set(urls) | set(stored))
    parts = {n: {"part_number": n, "etag": etag} for n, etag in stored.items()}
    todo = [n for n in numbers if n not in stored]
    done, total = len(parts), len(numbers)
    if progress:
        progress(done, total)
    if todo:
        with raw_client() as client, ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            futures = [pool.submit(_put_part, client, path, n, part_size, urls[n], attempts, refresh) for n in todo]
            try:
                for future in futures:
                    part = future.result()
                    parts[part["part_number"]] = part
                    done += 1
                    if on_part:
                        on_part(part)
                    if progress:
                        progress(done, total)
            except BaseException:
                pool.shutdown(wait=True, cancel_futures=True)
                raise
    return [parts[n] for n in numbers]
