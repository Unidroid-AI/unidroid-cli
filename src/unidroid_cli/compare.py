"""Compare a local `udcli submission eval` run with what validators reported on a submission."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path


def local_config_sha256(results_path: Path) -> str | None:
    """sha256 of the eval.yaml a `udcli submission eval` run used: <run>/config/eval.yaml next to <run>/out/."""
    cfg = results_path.parent.parent / "config" / "eval.yaml"
    return hashlib.sha256(cfg.read_bytes()).hexdigest() if cfg.is_file() else None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


@dataclass
class ValidatorRow:
    name: str
    score: float
    success_rate: float | None
    episodes: int | None


@dataclass
class Comparison:
    local_score: float | None
    local_success_rate: float | None
    local_episodes: int | None
    platform_score: float | None
    validators: list[ValidatorRow]
    config: str  # same | different | unknown

    @property
    def gap(self) -> float | None:
        if self.local_score is None or self.platform_score is None:
            return None
        return self.local_score - self.platform_score


def compare(local: dict, phase: dict, local_sha: str | None) -> Comparison:
    """``phase`` is one entry of ``evaluation.phases`` from GET /v1/submissions/{id}."""
    metrics = local.get("metrics") if isinstance(local.get("metrics"), dict) else {}
    episodes = _number(metrics.get("episodes"))
    scored = [r for r in phase.get("results") or [] if r.get("status") == "scored" and r.get("score") is not None]
    rows = []
    for r in scored:
        name = r.get("name") or (f"uid {r['uid']}" if r.get("uid") is not None else r["hotkey"][:10])
        m = r.get("metrics") or {}
        count = _number(m.get("episodes"))
        rows.append(ValidatorRow(name, float(r["score"]), _number(m.get("success_rate")),
                                 int(count) if count is not None else None))
    if local_sha is None:
        config = "unknown"
    else:
        config = "same" if local_sha == phase.get("config_sha256") else "different"
    return Comparison(_number(local.get("score")), _number(metrics.get("success_rate")),
                      int(episodes) if episodes is not None else None, phase.get("score"), rows, config)
