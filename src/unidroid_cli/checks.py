"""Pre-submission checks.

The defaults reject pickle files. Callers can pass extra rules::

    {"required_files": ["*.safetensors"],
     "forbidden_files": ["*.pkl", "*.pt"],
     "max_total_bytes": 20000000000}
"""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

PICKLE_FILES = ["*.pkl", "*.pickle", "*.joblib", "*.dill"]
# Refused by the backend unless the challenge's brain has submission_code.
CODE_FILES = ["*.py", "*.pyc", "*.pyo", "*.pyd", "*.so", "*.dll", "*.dylib", "*.exe", "*.sh", "*.bash",
              "*.bat", "*.cmd", "*.ps1", "*.whl", "*.egg", "*.jar", "*.ipynb"]
DEFAULT_RULES = {"forbidden_files": PICKLE_FILES}


def challenge_rules(challenge: dict) -> dict:
    """The file rules the backend applies to this challenge's brain."""
    brain = challenge.get("brain") or {}
    return {} if brain.get("submission_code") else {"forbidden_files": PICKLE_FILES + CODE_FILES}


def check(files: list[tuple[str, int]], rules: dict | None) -> list[str]:
    rules = {**DEFAULT_RULES, **(rules or {})}
    paths = [p for p, _ in files]
    problems = []
    for pattern in rules.get("required_files", []):
        if not any(fnmatch(p, pattern) for p in paths):
            problems.append(f"missing required file matching '{pattern}'")
    for pattern in rules.get("forbidden_files", []):
        bad = [p for p in paths if fnmatch(p, pattern) or fnmatch(p.rsplit("/", 1)[-1].lower(), pattern)]
        if bad:
            problems.append(f"forbidden file(s) {', '.join(bad[:5])} (pattern '{pattern}')")
    limit = rules.get("max_total_bytes")
    total = sum(size for _, size in files)
    if limit and total > limit:
        problems.append(f"total size {total / 1e9:.2f} GB exceeds the limit of {limit / 1e9:.2f} GB")
    return problems


def local_files(root: Path) -> list[tuple[str, int]]:
    return [(p.relative_to(root).as_posix(), p.stat().st_size) for p in sorted(root.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(root).parts and ".cache" not in p.relative_to(root).parts]
