"""Pre-submission checks against a challenge's ``submission_rules``.

Rules (all optional), set per challenge by admins::

    {"required_files": ["config.json", "*.safetensors"],
     "forbidden_files": ["*.pkl", "*.pt"],
     "config_file": "config.json",
     "config_required_keys": ["type"],
     "max_total_bytes": 20000000000}
"""

from __future__ import annotations

import json
from fnmatch import fnmatch
from pathlib import Path

DEFAULT_RULES = {"required_files": ["config.json"], "forbidden_files": ["*.pkl", "*.pickle"]}


def check(files: list[tuple[str, int]], rules: dict | None, config: dict | None) -> list[str]:
    rules = {**DEFAULT_RULES, **(rules or {})}
    paths = [p for p, _ in files]
    problems = []
    for pattern in rules.get("required_files", []):
        if not any(fnmatch(p, pattern) for p in paths):
            problems.append(f"missing required file matching '{pattern}'")
    for pattern in rules.get("forbidden_files", []):
        bad = [p for p in paths if fnmatch(p, pattern)]
        if bad:
            problems.append(f"forbidden file(s) {', '.join(bad[:5])} (pattern '{pattern}')")
    limit = rules.get("max_total_bytes")
    total = sum(size for _, size in files)
    if limit and total > limit:
        problems.append(f"total size {total / 1e9:.2f} GB exceeds the limit of {limit / 1e9:.2f} GB")
    keys = rules.get("config_required_keys") or []
    if keys:
        if config is None:
            problems.append(f"{rules.get('config_file', 'config.json')} is missing or not valid JSON")
        else:
            missing = [k for k in keys if k not in config]
            if missing:
                problems.append(f"config is missing keys: {', '.join(missing)}")
    return problems


def local_files(root: Path) -> list[tuple[str, int]]:
    return [(p.relative_to(root).as_posix(), p.stat().st_size) for p in sorted(root.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(root).parts and ".cache" not in p.relative_to(root).parts]


def local_config(root: Path, rules: dict | None) -> dict | None:
    path = root / (rules or {}).get("config_file", "config.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
