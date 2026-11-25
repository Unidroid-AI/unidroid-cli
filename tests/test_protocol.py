import hashlib
import json
from pathlib import Path

import pytest

from unidroid_cli import protocol

VECTORS = json.loads((Path(__file__).parent / "protocol_vectors.json").read_text(encoding="utf-8"))


def test_manifest_hash():
    files = [tuple(f) for f in VECTORS["manifest"]["files"]]
    assert protocol.manifest_hash(files) == VECTORS["manifest"]["manifest_hash"]
    assert protocol.manifest_hash(reversed(files)) == VECTORS["manifest"]["manifest_hash"]


def test_git_blob_id():
    v = VECTORS["git_blob_id"]
    assert protocol.git_blob_id(v["data_utf8"].encode()) == v["blob_id"]


def test_canonical_json():
    sub = VECTORS["submission"]
    assert protocol.canonical_json(sub["payload"]) == sub["canonical_utf8"].encode()


def test_bundle_vectors():
    w = VECTORS["weights_digest"]
    assert protocol.weights_digest(w["weights"]) == w["digest"]
    b = VECTORS["bundle"]
    data = protocol.bundle_zip({k: v.encode() for k, v in b["files_utf8"].items()})
    assert hashlib.sha256(data).hexdigest() == b["zip_sha256"] and len(data) == b["zip_size"]
    p = VECTORS["bundle_submission"]["payload"]
    built = protocol.bundle_submission_payload(**{k: p[k] for k in p if k not in ("type", "terms")})
    assert built == p
    assert protocol.canonical_json(built) == VECTORS["bundle_submission"]["canonical_utf8"].encode()


def test_reference_signature_verifies():
    sr25519 = pytest.importorskip("sr25519")
    sub = VECTORS["submission"]
    assert sr25519.verify(bytes.fromhex(sub["signature_hex"]), sub["canonical_utf8"].encode(),
                          bytes.fromhex(VECTORS["public_key_hex"]))


def test_request_message():
    r = VECTORS["request"]
    msg = protocol.request_message(r["method"], r["path"], r["timestamp"], r["nonce"], r["body_utf8"].encode())
    assert msg == r["message_utf8"].encode()


def test_result_and_bundle_entry_parity_vectors():
    from unidroid_cli import agent

    res = VECTORS["result"]
    assert hashlib.sha256(protocol.canonical_json(res["results"])).hexdigest() == res["results_sha256"]
    assert protocol.canonical_json(res["payload"]) == res["canonical_utf8"].encode("utf-8")

    for valid_path in VECTORS["bundle_entry_cases"]["valid"]:
        assert agent.bundle_entry_problem(valid_path) is None, valid_path
    for invalid_path in VECTORS["bundle_entry_cases"]["invalid"]:
        assert agent.bundle_entry_problem(invalid_path) is not None, invalid_path
