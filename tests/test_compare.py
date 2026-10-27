import hashlib
from pathlib import Path

from unidroid_cli import compare


def test_compare_scores_config_and_groups(tmp_path: Path):
    cfg = b"num_episodes: 4\n"
    (tmp_path / "config").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "config" / "eval.yaml").write_bytes(cfg)
    results = tmp_path / "out" / "results.json"
    local = {"score": 0.75, "episodes": [
        {"benchmark": "a", "task": "pick", "success": True}, {"benchmark": "a", "task": "pick", "success": True},
        {"benchmark": "b", "task": "", "success": False}]}
    phase = {
        "config_sha256": hashlib.sha256(cfg).hexdigest(), "score": 0.5,
        "results": [
            {"hotkey": "5Abc", "uid": 3, "name": "", "status": "scored", "score": 0.5,
             "breakdown": [{"benchmark": "a", "task": "pick", "success_rate": 0.5}]},
            {"hotkey": "5Def", "uid": None, "name": "val", "status": "failed", "score": None},
        ],
    }
    c = compare.compare(local, phase, compare.local_config_sha256(results))
    assert c.config == "same" and c.gap == 0.25
    assert c.validator_scores == [("uid 3", 0.5)]
    a, b = c.groups
    assert (a.benchmark, a.local, a.validators, a.gap) == ("a", 1.0, [0.5], 0.5)
    assert (b.benchmark, b.local, b.validators, b.gap) == ("b", 0.0, [], None)

    phase["config_sha256"] = "0" * 64
    assert compare.compare(local, phase, compare.local_config_sha256(results)).config == "different"
    assert compare.compare(local, phase, compare.local_config_sha256(tmp_path / "x" / "y" / "r.json")).config == "unknown"
