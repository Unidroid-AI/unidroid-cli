"""Client side of the Unidroid wire protocol (see unidroid-backend/PROTOCOL.md).

Implemented independently; tests/protocol_vectors.json is the shared reference.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Iterable, Mapping
from typing import Any

SUBMISSION_TYPE = "unidroid.submission.v1"
BUNDLE_SUBMISSION_TYPE = "unidroid.submission.v2"
BUNDLE_DATE_TIME = (1980, 1, 1, 0, 0, 0)
BUNDLE_FILE_MODE = 0o100644
COLDKEY_TYPE = "unidroid.coldkey.v1"
PUBLICATION_TERMS = "unidroid.publish-winners.v1"


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def manifest_hash(entries: Iterable[tuple[str, str]]) -> str:
    lines = "".join(f"{path}:{digest}\n" for path, digest in sorted(entries))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def submission_payload(*, challenge_id: str, hotkey: str, hf_repo: str, commit_sha: str, manifest_hash: str,
                       nonce: str, timestamp: int) -> dict[str, Any]:
    return {
        "type": SUBMISSION_TYPE,
        "challenge_id": challenge_id,
        "hotkey": hotkey,
        "hf_repo": hf_repo,
        "commit_sha": commit_sha,
        "manifest_hash": manifest_hash,
        "terms": PUBLICATION_TERMS,
        "nonce": nonce,
        "timestamp": timestamp,
    }


def weights_digest(weights: Mapping[str, str]) -> str:
    """manifest_hash over agent.yaml's ``weights`` map (path under weights/ -> sha256)."""
    return manifest_hash((path, str(digest).lower()) for path, digest in weights.items())


def write_bundle_zip(out, files: Iterable[tuple[str, Any]]) -> None:
    """Write the deterministic bundle archive. ``files`` yields (archive path, bytes or a local Path)."""
    entries = sorted(files, key=lambda item: item[0])
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for path, source in entries:
            info = zipfile.ZipInfo(path, date_time=BUNDLE_DATE_TIME)
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3
            info.external_attr = BUNDLE_FILE_MODE << 16
            data = source if isinstance(source, bytes) else source.read_bytes()
            zf.writestr(info, data)


def bundle_zip(files: Mapping[str, bytes]) -> bytes:
    buf = io.BytesIO()
    write_bundle_zip(buf, files.items())
    return buf.getvalue()


def bundle_submission_payload(*, challenge_id: str, hotkey: str, hf_repo: str, commit_sha: str, manifest_hash: str,
                              bundle_sha256: str, bundle_size: int, agent_yaml_sha256: str, weights_digest: str,
                              nonce: str, timestamp: int) -> dict[str, Any]:
    return {
        "type": BUNDLE_SUBMISSION_TYPE,
        "challenge_id": challenge_id,
        "hotkey": hotkey,
        "hf_repo": hf_repo,
        "commit_sha": commit_sha,
        "manifest_hash": manifest_hash,
        "bundle_sha256": bundle_sha256,
        "bundle_size": bundle_size,
        "agent_yaml_sha256": agent_yaml_sha256,
        "weights_digest": weights_digest,
        "terms": PUBLICATION_TERMS,
        "nonce": nonce,
        "timestamp": timestamp,
    }


def coldkey_message(*, user_id: int, coldkey: str, nonce: str) -> bytes:
    return canonical_json({"type": COLDKEY_TYPE, "user_id": user_id, "coldkey": coldkey, "nonce": nonce})
