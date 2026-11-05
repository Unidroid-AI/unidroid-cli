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


def download(repo: str, sha: str, token: str | None, dest) -> None:
    """Every file of one commit into ``dest``. Hugging Face's ``.cache/`` and ``.gitattributes`` are removed."""
    import shutil
    from pathlib import Path

    from huggingface_hub import snapshot_download

    dest = Path(dest)
    try:
        snapshot_download(repo, revision=sha, token=token or False, local_dir=dest)
    except Exception as exc:  # noqa: BLE001
        raise HfRepoError(f"cannot download {repo}@{sha}: {exc}") from exc
    shutil.rmtree(dest / ".cache", ignore_errors=True)
    (dest / ".gitattributes").unlink(missing_ok=True)


HF_GENERATED = (".gitattributes",)


def comparable(files: list[RepoFile], declared: dict[str, str]) -> dict[str, RepoFile]:
    """The files that must equal agent.yaml: .gitattributes and an undeclared README.md are left out."""
    return {f.path: f for f in files
            if f.path not in HF_GENERATED and not (f.path == "README.md" and "README.md" not in declared)}


def weights_problems(files: list[RepoFile], declared: dict[str, str], local: dict | None = None) -> list[str]:
    """Differences between a commit and agent.yaml. Files without LFS have only a git blob id on Hugging Face,
    so they are compared with the local file's blob id; pass ``local`` (path -> LocalWeight) to check them."""
    remote = comparable(files, declared)
    problems = []
    for path in sorted(set(remote) | set(declared)):
        f = remote.get(path)
        if f is None:
            problems.append(f"{path}: in agent.yaml, not at the commit")
        elif path not in declared:
            problems.append(f"{path}: at the commit, not in agent.yaml")
        elif f.lfs and f.hash.lower() != declared[path]:
            problems.append(f"{path}: sha256 at the commit differs from agent.yaml")
        elif not f.lfs and local is not None:
            mine = local.get(path)
            if mine is None or mine.sha256 != declared[path] or mine.blob_id != f.hash:
                problems.append(f"{path}: file at the commit differs from the local file hashed in agent.yaml")
    return problems


def push_weights(repo: str, files: dict[str, object], token: str, *, private: bool = True,
                 message: str = "Upload weights with udcli") -> str:
    """Make the repo's main branch hold exactly ``files`` (path in repo -> local file) and return the commit SHA.

    Files are sent with the Hub's LFS/Xet upload, which skips content the Hub already has. Files that are no
    longer declared are deleted in the same commit.
    """
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi

    api = HfApi(token=token)
    try:
        api.create_repo(repo, private=private, exist_ok=True, repo_type="model")
        try:
            existing = [f.path for f in resolve(repo, "main", token).files]
        except HfRepoError:
            existing = []
        operations: list = [CommitOperationAdd(path_in_repo=p, path_or_fileobj=str(path))
                            for p, path in sorted(files.items())]
        operations += [CommitOperationDelete(path_in_repo=p) for p in existing
                       if p not in files and p not in HF_GENERATED and p != "README.md"]
        info = api.create_commit(repo, operations=operations, commit_message=message)
    except HfRepoError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HfRepoError(f"upload to {repo} failed: {exc}") from exc
    return info.oid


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
