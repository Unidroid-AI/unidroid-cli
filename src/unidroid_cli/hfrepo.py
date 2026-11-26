"""Hugging Face access from the miner's machine (HF_TOKEN or `hf auth login`; never sent to Unidroid)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from . import protocol

DATASET_REPO_RE = re.compile(r"^[A-Za-z0-9][\w.-]{0,95}/[\w.-]{1,96}$")
_HF_DATASET_PREFIXES = (
    "https://huggingface.co/datasets/",
    "https://www.huggingface.co/datasets/",
)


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


def token_source(explicit: str | None = None) -> str:
    """Where ``local_token`` found the token, for error messages."""
    import os

    if explicit:
        return "HF_TOKEN (environment)" if os.environ.get("HF_TOKEN") == explicit else "--hf-token"
    return "your saved `hf auth login` session"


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


def download(repo: str, sha: str, token: str | None, dest, *, declared: dict[str, str] | None = None) -> None:
    """Every file of one commit into ``dest``. Hugging Face's ``.cache/``, ``.gitattributes``, and undeclared README.md are removed."""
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
    if declared is not None and "README.md" not in declared:
        (dest / "README.md").unlink(missing_ok=True)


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


def _status(exc: Exception) -> int | None:
    return getattr(getattr(exc, "response", None), "status_code", None)


def _cannot_write(repo: str, who: str | None = None, source: str | None = None) -> str:
    owner = repo.split("/")[0]
    where = f" (taken from {source})" if source else ""
    as_who = f" The token{where} belongs to {who!r}." if who else ""
    return (f"this Hugging Face token cannot write to {owner!r}.{as_who}\n"
            f"Fix it with one of:\n"
            f"  1. Pass a write token for {owner!r}:  --hf-token hf_xxx   (or export HF_TOKEN=hf_xxx).\n"
            f"     Create it at https://huggingface.co/settings/tokens - a classic token needs the 'write' role; "
            f"a fine-grained token needs repo.write on {owner!r}.\n"
            f"     An explicit --hf-token / HF_TOKEN overrides the saved `hf auth login` token.\n"
            f"  2. Create {repo} on huggingface.co first (with an account that can write to {owner!r}), "
            f"then rerun with that account's token.\n"
            f"  3. Push weights/ yourself and rerun with --skip-upload (add --revision <sha> if not on main).")


def check_can_push(repo: str, token: str, source: str | None = None) -> None:
    """Fail before any hashing or fee when the token cannot write to the repo's namespace.

    Raises HfRepoError for a bad or read-only token, or for a namespace the token has no write access to.
    Network problems are not treated as a refusal: the push itself will then report them.
    """
    owner = repo.split("/")[0] if "/" in repo else ""
    try:
        who = verify_write_token(token)
    except HfRepoError as exc:
        if "invalid Hugging Face token" in str(exc) and _status(exc.__cause__ or exc) is None:
            return  # could not reach Hugging Face; do not block
        raise
    if not owner:
        return
    name = who.get("name")
    if owner == name:
        return
    for org in who.get("orgs") or []:
        if org.get("name") == owner:
            if org.get("roleInOrg") == "read":
                raise HfRepoError(f"you are a read-only member of {owner!r} on Hugging Face; ask for write access")
            break
    else:
        raise HfRepoError(_cannot_write(repo, name, source))
    token_info = (who.get("auth") or {}).get("accessToken") or {}
    fine = token_info.get("fineGrained") or {}
    if token_info.get("role") == "fineGrained" and not any(
        (p or "").startswith("repo.write") for p in fine.get("global") or []
    ):
        scoped = [s for s in fine.get("scoped") or []
                  if (s.get("entity") or {}).get("name") in (owner, repo)]
        if not any("repo.write" in (s.get("permissions") or []) for s in scoped):
            raise HfRepoError(_cannot_write(repo, name, source))


def push_weights(repo: str, files: dict[str, object], token: str, *, private: bool = True,
                 message: str = "Upload weights with udcli", on_delete=None) -> str:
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
        stale = [p for p in existing if p not in files and p not in HF_GENERATED and p != "README.md"]
        if stale and on_delete:
            on_delete(sorted(stale))
        operations += [CommitOperationDelete(path_in_repo=p) for p in stale]
        info = api.create_commit(repo, operations=operations, commit_message=message)
    except HfRepoError:
        raise
    except Exception as exc:  # noqa: BLE001
        if _status(exc) == 403 or "403 Forbidden" in str(exc):
            raise HfRepoError(f"upload to {repo} refused: {_cannot_write(repo)}\n\nHugging Face said: {exc}") from exc
        raise HfRepoError(f"upload to {repo} failed: {exc}") from exc
    return info.oid


def normalize_dataset_repo(repo: str) -> str:
    """Accept either ``<org>/<name>`` or ``https://huggingface.co/datasets/<org>/<name>``."""
    cleaned = repo.strip().rstrip("/")
    for prefix in _HF_DATASET_PREFIXES:
        if cleaned.lower().startswith(prefix):
            parts = cleaned[len(prefix):].split("/")
            if len(parts) >= 2:
                cleaned = f"{parts[0]}/{parts[1]}"
            break
    if not DATASET_REPO_RE.match(cleaned):
        raise HfRepoError(f"{repo!r}: expected a Hugging Face dataset repo in <org>/<name> form")
    return cleaned


def dataset_url(repo: str) -> str:
    return f"https://huggingface.co/datasets/{normalize_dataset_repo(repo)}"


def verify_write_token(token: str) -> dict:
    """Confirm the token authenticates on Hugging Face and is not explicitly read-only."""
    from huggingface_hub import HfApi

    try:
        who = HfApi(token=token).whoami()
    except Exception as exc:  # noqa: BLE001
        raise HfRepoError(f"invalid Hugging Face token: {exc}") from exc
    role = ((who.get("auth") or {}).get("accessToken") or {}).get("role")
    if role == "read":
        raise HfRepoError("this Hugging Face token is read-only; pass a token with write permission")
    return who


def push_dataset_sample(repo: str, files: dict[str, Path], token: str, *, private: bool = False,
                        message: str = "Upload dataset sample preview with udcli") -> tuple[str, str]:
    """Create or update a Hugging Face dataset repo so ``main`` holds ``files``. Returns (commit_sha, url)."""
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi

    repo_id = normalize_dataset_repo(repo)
    api = HfApi(token=token)
    try:
        api.create_repo(repo_id, private=private, exist_ok=True, repo_type="dataset")
        try:
            existing_info = api.dataset_info(repo_id, revision="main", token=token)
            existing = [sib.rfilename for sib in (existing_info.siblings or [])]
        except Exception:  # noqa: BLE001 - empty or brand-new repo
            existing = []
        operations: list = [CommitOperationAdd(path_in_repo=p, path_or_fileobj=str(path))
                            for p, path in sorted(files.items())]
        operations += [CommitOperationDelete(path_in_repo=p) for p in existing
                       if p not in files and p not in HF_GENERATED]
        info = api.create_commit(repo_id, operations=operations, commit_message=message, repo_type="dataset")
    except HfRepoError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HfRepoError(f"sample upload to Hugging Face dataset {repo_id} failed: {exc}") from exc
    return info.oid, dataset_url(repo_id)

