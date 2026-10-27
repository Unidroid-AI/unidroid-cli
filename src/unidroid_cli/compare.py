"""Compare a local `udcli eval local` run with what validators reported on a submission."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from pathlib import Path


def episode_groups(results: dict) -> dict[tuple[str, str], tuple[int, int]]:
    """(benchmark, task) -> (episodes, successes). Same grouping as the platform's breakdown."""
    out: dict[tuple[str, str], list[int]] = {}
    for ep in results.get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        key = (str(ep.get("benchmark") or ""), str(ep.get("task") or ""))
        g = out.setdefault(key, [0, 0])
        g[0] += 1
        g[1] += ep.get("success") is True
    return {k: (v[0], v[1]) for k, v in out.items()}


def local_config_sha256(results_path: Path) -> str | None:
    """sha256 of the eval.yaml an `udcli eval local` run used: <run>/config/eval.yaml next to <run>/out/."""
    cfg = results_path.parent.parent / "config" / "eval.yaml"
    return hashlib.sha256(cfg.read_bytes()).hexdigest() if cfg.is_file() else None


@dataclass
class GroupRow:
    benchmark: str
    task: str
    local: float | None
    validators: list[float] = field(default_factory=list)

    @property
    def gap(self) -> float | None:
        if self.local is None or not self.validators:
            return None
        return self.local - sum(self.validators) / len(self.validators)


@dataclass
class Comparison:
    local_score: float | None
    platform_score: float | None
    validator_scores: list[tuple[str, float]]
    config: str  # same | different | unknown
    groups: list[GroupRow]

    @property
    def gap(self) -> float | None:
        if self.local_score is None or self.platform_score is None:
            return None
        return self.local_score - self.platform_score


def _rate(episodes: int, successes: int) -> float:
    return successes / episodes if episodes else 0.0


def compare(local: dict, phase: dict, local_sha: str | None) -> Comparison:
    """``phase`` is one entry of ``evaluation.phases`` from GET /v1/submissions/{id}."""
    score = local.get("score")
    local_score = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) \
        and math.isfinite(score) else None
    scored = [r for r in phase.get("results") or [] if r.get("status") == "scored" and r.get("score") is not None]
    names = [(r.get("name") or (f"uid {r['uid']}" if r.get("uid") is not None else r["hotkey"][:10]), float(r["score"]))
             for r in scored]
    if local_sha is None:
        config = "unknown"
    else:
        config = "same" if local_sha == phase.get("config_sha256") else "different"

    rows: dict[tuple[str, str], GroupRow] = {}
    for key, (n, s) in episode_groups(local).items():
        rows[key] = GroupRow(key[0], key[1], _rate(n, s))
    for r in scored:
        for g in r.get("breakdown") or []:
            key = (g.get("benchmark") or "", g.get("task") or "")
            rows.setdefault(key, GroupRow(key[0], key[1], None)).validators.append(float(g.get("success_rate") or 0.0))
    groups = sorted(rows.values(), key=lambda g: (g.benchmark, g.task))
    return Comparison(local_score, phase.get("score"), names, config, groups)
