"""Unpack zip and tar archives into a folder, refusing anything that would land outside it."""

from __future__ import annotations

import stat
import tarfile
import zipfile
from pathlib import Path


class UnsafeArchive(Exception):
    pass


def _inside(root: Path, name: str) -> Path:
    dest = (root / name).resolve()
    if dest != root and root not in dest.parents:
        raise UnsafeArchive(f"refusing to extract {name!r}: it points outside the target folder")
    return dest


def _zip_members(zf: zipfile.ZipFile, root: Path) -> list[zipfile.ZipInfo]:
    members = []
    for info in zf.infolist():
        name = info.filename
        if name.startswith(("/", "\\")) or (len(name) > 1 and name[1] == ":") or "\\" in name:
            raise UnsafeArchive(f"refusing to extract {name!r}: use relative paths with '/' separators")
        mode = info.external_attr >> 16
        if mode and (stat.S_ISLNK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISFIFO(mode)):
            raise UnsafeArchive(f"refusing to extract {name!r}: only files and folders are allowed")
        _inside(root, name)
        members.append(info)
    return members


def _tar_members(tar: tarfile.TarFile, root: Path):
    for member in tar.getmembers():
        if not (member.isfile() or member.isdir()):  # links and devices can point outside the folder
            raise UnsafeArchive(f"refusing to extract {member.name!r}: only files and folders are allowed")
        _inside(root, member.name)
        yield member


def safe_extract(archive: Path, target: Path) -> Path:
    """Unpack ``archive`` (.zip, .tar, .tar.gz, .tgz) into ``target``, created if needed. Every member is checked
    before anything is written."""
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(target, members=_zip_members(zf, root))
        return target
    with tarfile.open(archive) as tar:
        members = list(_tar_members(tar, root))
        # the "data" filter (where available) also drops special files and permission bits
        extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(target, members=members, **extra)  # noqa: S202 - members are checked above
    return target
