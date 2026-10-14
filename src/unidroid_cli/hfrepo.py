"""Read-only Hugging Face access from the miner's machine (token: --hf-token, HF_TOKEN or `hf auth login`)."""

from __future__ import annotations

import json
from dataclasses import dataclass

from . import protocol


@dataclass(frozen=True)
class RepoFile:
    path: str
    hash: str
    size: int
    lfs: bool


@dataclass
class RepoSnapshot:
    repo: str
    commit_sha: str
    files: list[RepoFile]

    @property
    def manifest_hash(self) -> str:
        return protocol.manifest_hash((f.path, f.hash) for f in self.files)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)


class HfRepoError(Exception):
    pass


def local_token(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    from huggingface_hub import get_token

    return get_token()


def resolve(repo: str, revision: str, token: str | None) -> RepoSnapshot:
    """Resolve a branch/tag/sha to the exact commit and its file listing (no download)."""
    from huggingface_hub import HfApi

    try:
        info = HfApi().model_info(repo, revision=revision, files_metadata=True, token=token or False)
    except Exception as exc:  # noqa: BLE001
        raise HfRepoError(f"cannot read {repo}@{revision} on Hugging Face: {exc}") from exc
    files = []
    for sib in info.siblings or []:
        if sib.lfs is not None:
            sha256 = sib.lfs.sha256 if hasattr(sib.lfs, "sha256") else sib.lfs["sha256"]
            files.append(RepoFile(sib.rfilename, sha256, int(sib.size or 0), True))
        else:
            files.append(RepoFile(sib.rfilename, sib.blob_id or "", int(sib.size or 0), False))
    return RepoSnapshot(repo, info.sha, files)


def read_json_file(repo: str, sha: str, path: str, token: str | None) -> dict | None:
    from huggingface_hub import hf_hub_download

    try:
        local = hf_hub_download(repo, path, revision=sha, token=token or False)
    except Exception:  # noqa: BLE001
        return None
    try:
        with open(local, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None
