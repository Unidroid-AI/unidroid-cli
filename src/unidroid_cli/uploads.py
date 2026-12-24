"""Multipart upload to presigned URLs. ``udbench.transfer`` does the work, through udcli's HTTP client."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from udbench.transfer import PartUploadError
from udbench.transfer import upload_parts as _upload_parts

from .http import raw_client

__all__ = ["PartUploadError", "upload_parts"]


def upload_parts(path: Path, part_size: int, urls: Mapping[int, str], **options: Any) -> list[dict]:
    """``udbench.transfer.upload_parts``, which lists the options."""
    return _upload_parts(path, part_size, urls, connect=raw_client, **options)
