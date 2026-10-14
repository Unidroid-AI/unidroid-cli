"""Client side of the Unidroid wire protocol (see unidroid-backend/PROTOCOL.md).

Implemented independently; tests/protocol_vectors.json is the shared reference.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

SUBMISSION_TYPE = "unidroid.submission.v1"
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


def coldkey_message(*, user_id: int, coldkey: str, nonce: str) -> bytes:
    return canonical_json({"type": COLDKEY_TYPE, "user_id": user_id, "coldkey": coldkey, "nonce": nonce})
