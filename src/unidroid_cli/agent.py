"""brain-comm submissions (agent.yaml, brain/, train/, weights/): weight hashes, checks and the bundle ZIP.

The rules mirror PROTOCOL.md section 4 and the backend's ``services/bundle.py``.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from . import protocol

AGENT_YAML = "agent.yaml"
WEIGHTS_DIR = "weights"
# Never hashed, never uploaded.
IGNORED_NAMES = (".DS_Store", "Thumbs.db", "*.swp", "*.swo", "*~")
IGNORED_DIRS = (".cache", ".git", "__pycache__")
ROOT_FILE_PREFIXES = ("README", "LICENSE", "NOTICE")
ROOT_DIRS = ("brain", "train", "tests", "docs")
REQUIRED_DIRS = ("brain", "train")
REFUSED_FILES = (
    "*.pyc", "*.pyo", "*.pkl", "*.pickle", "*.joblib", "*.dill",
    "*.so", "*.pyd", "*.dll", "*.dylib", "*.exe",
    "*.zip", "*.tar", "*.gz", "*.tgz", "*.bz2", "*.xz", "*.7z", "*.rar", "*.whl", "*.egg", "*.jar",
)
# Left out of the bundle without a warning.
BUNDLE_JUNK = ("*.pyc", "*.pyo", ".DS_Store", "Thumbs.db", "*.swp", "*.swo", "*~")
BUNDLE_MAX_BYTES = 256 * 1024 * 1024
BUNDLE_MAX_FILES = 2000
BUNDLE_MAX_FILE_BYTES = 32 * 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_UNSAFE_KEY = re.compile(r"[:#\"'\x00-\x1f\x7f]")
_WEIGHTS_LINE = re.compile(r"^weights\s*:(.*)$")


class AgentError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class LocalWeight:
    path: str  # relative to weights/
    size: int
    sha256: str
    blob_id: str  # git blob SHA-1, what Hugging Face lists for files without LFS


# ---------------------------------------------------------------- paths

def path_problem(path: str) -> str | None:
    if not path or len(path) > 400:
        return "empty or too long path"
    if "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return f"{path}: use relative paths with '/' separators"
    if unicodedata.normalize("NFC", path) != path:
        return f"{path}: path is not NFC-normalized"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return f"{path}: control characters in path"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return f"{path}: empty, '.' or '..' path segment"
    return None


def weights_path_problem(path: str) -> str | None:
    problem = path_problem(path)
    if problem:
        return problem
    if _UNSAFE_KEY.search(path) or path != path.strip():
        return f"{path}: weights paths cannot hold ':', '#', quotes or surrounding spaces"
    if any(part.startswith(".") for part in path.split("/")):
        return f"{path}: dot files are not allowed in weights/ (brain-comm check refuses them)"
    return None


def bundle_entry_problem(path: str) -> str | None:
    problem = path_problem(path)
    if problem:
        return problem
    parts = path.split("/")
    if any(part.startswith(".") for part in parts):
        return f"{path}: dot files are not allowed in the bundle"
    if "__pycache__" in parts:
        return f"{path}: __pycache__ is not allowed in the bundle"
    if parts[0] == WEIGHTS_DIR:
        return f"{path}: weights/ goes to Hugging Face, not into the bundle"
    if len(parts) == 1:
        if path != AGENT_YAML and not path.upper().startswith(ROOT_FILE_PREFIXES):
            return f"{path}: only agent.yaml, README, LICENSE and NOTICE files may sit at the root"
    elif parts[0] not in ROOT_DIRS:
        return f"{path}: top-level directory must be one of {', '.join(d + '/' for d in ROOT_DIRS)}"
    if any(fnmatch(parts[-1].lower(), pattern) for pattern in REFUSED_FILES):
        return f"{path}: compiled code, pickles and archives are not allowed in the bundle"
    return None


def _ignored(rel_parts: tuple[str, ...]) -> bool:
    return any(p in IGNORED_DIRS for p in rel_parts[:-1]) or any(fnmatch(rel_parts[-1], pat) for pat in IGNORED_NAMES)


# ---------------------------------------------------------------- weights

def weight_files(root: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """(relative path, file) for every file under weights/ that is hashed, and the problems found."""
    weights = root / WEIGHTS_DIR
    files, problems = [], []
    if not weights.is_dir():
        return [], ["missing directory: weights/"]
    for path in sorted(weights.rglob("*")):
        rel = path.relative_to(weights)
        if _ignored(rel.parts) or path.is_dir():
            continue
        name = rel.as_posix()
        if path.is_symlink():
            problems.append(f"weights/{name}: symlinks are not allowed")
            continue
        problem = weights_path_problem(name)
        if problem:
            problems.append(f"weights/{problem}")
            continue
        files.append((name, path))
    lowered = [n.lower() for n, _ in files]
    if len(set(lowered)) != len(lowered):
        problems.append("weights/: two paths differ only by case")
    return files, problems


def hash_file(path: Path) -> tuple[int, str, str]:
    size = path.stat().st_size
    sha256 = hashlib.sha256()
    sha1 = hashlib.sha1(b"blob %d\0" % size)  # noqa: S324 - git's blob id
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 << 20), b""):
            sha256.update(chunk)
            sha1.update(chunk)
    return size, sha256.hexdigest(), sha1.hexdigest()


def hash_weights(root: Path, progress: Callable[[str, int, int], None] = lambda path, done, total: None,
                 ) -> dict[str, LocalWeight]:
    """Stream-hash every weights file. Raises AgentError when weights/ holds files that cannot be submitted."""
    files, problems = weight_files(root)
    if problems:
        raise AgentError(problems)
    out: dict[str, LocalWeight] = {}
    for i, (name, path) in enumerate(files, start=1):
        progress(name, i, len(files))
        size, sha256, blob = hash_file(path)
        out[name] = LocalWeight(name, size, sha256, blob)
    return out


# ---------------------------------------------------------------- agent.yaml

def load_yaml(text: str) -> dict[str, Any]:
    """brain-comm's ``yaml_min.load_yaml``: flat and one-level maps of scalars."""
    lines = []
    for number, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        if "\t" in raw[:indent]:
            raise ValueError(f"tabs are not allowed in indentation (line {number})")
        lines.append((number, indent, stripped.strip()))
    result, index = _parse_map(lines, 0, 0)
    if index != len(lines):
        raise ValueError(f"unexpected content at line {lines[index][0]}")
    return result


def _parse_map(lines, index: int, indent: int):
    mapping: dict[str, Any] = {}
    while index < len(lines):
        number, level, content = lines[index]
        if level < indent:
            break
        if level > indent:
            raise ValueError(f"unexpected indent on line {number}")
        if content == "{}":
            raise ValueError(f"a bare mapping is not a document (line {number})")
        key, _, remainder = content.partition(":")
        key, remainder = key.strip(), remainder.strip()
        if not key:
            raise ValueError(f"missing key on line {number}")
        index += 1
        if remainder == "":
            if index >= len(lines) or lines[index][1] <= level:
                mapping[key] = {}
                continue
            mapping[key], index = _parse_map(lines, index, lines[index][1])
            continue
        mapping[key] = {} if remainder == "{}" else _scalar(remainder, number)
    return mapping, index


def _scalar(text: str, line: int):
    if text in ("null", "~", "Null", "NULL"):
        return None
    if text in ("true", "True"):
        return True
    if text in ("false", "False"):
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    if text[:1] in "{[":
        raise ValueError(f"unsupported value on line {line}: {text}")
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def read_agent(root: Path) -> tuple[str, dict]:
    path = root / AGENT_YAML
    if not path.is_file():
        raise AgentError([f"missing {AGENT_YAML}"])
    text = path.read_bytes().decode("utf-8")
    try:
        return text, load_yaml(text)
    except ValueError as exc:
        raise AgentError([f"{AGENT_YAML}: {exc}"]) from exc


def schema_problems(config: dict) -> list[str]:
    """brain-comm check's schema rules, plus the bundle's rules for weights paths."""
    problems = []
    entry = config.get("entry")
    if not isinstance(entry, str) or entry.count(":") != 1 or entry.startswith(":") or entry.endswith(":"):
        problems.append("entry must be 'module:Class'")
    for key in ("horizon", "action_dim"):
        value = config.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            problems.append(f"{key} must be an integer >= 1")
    memory = config.get("max_gpu_mem_gb")
    if memory is not None and (isinstance(memory, bool) or not isinstance(memory, (int, float)) or memory <= 0):
        problems.append("max_gpu_mem_gb must be a positive number when set")
    weights = config.get("weights")
    if not isinstance(weights, dict):
        problems.append("weights must be a mapping of relative path to sha256 (run `udcli submission hash`)")
        return problems
    for rel, digest in weights.items():
        problem = weights_path_problem(str(rel))
        if problem:
            problems.append(f"weights: {problem}")
        if not _HEX64.match(str(digest).lower()):
            problems.append(f"weights digest for {rel} is not 64 hex characters")
    return problems


def declared_weights(config: dict) -> dict[str, str]:
    weights = config.get("weights")
    return {str(k): str(v).lower() for k, v in weights.items()} if isinstance(weights, dict) else {}


def _digest_text(digest: str) -> str:
    # The minimal parser reads an all-digit value as an integer; quote it so it stays a string.
    return f'"{digest}"' if digest.isdigit() else digest


def rewrite_weights_block(text: str, weights: dict[str, str]) -> str:
    """Replace only the top-level ``weights:`` block with sorted ``path: sha256`` lines. Everything else stays."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    block = ["weights:"] + [f"  {path}: {_digest_text(digest)}" for path, digest in sorted(weights.items())]
    start = next((i for i, line in enumerate(lines) if _WEIGHTS_LINE.match(line)), None)
    if start is None:
        out = lines + block
    else:
        end = start + 1
        last = start
        while end < len(lines):
            line = lines[end]
            stripped = line.split("#", 1)[0].strip()
            if stripped and not line.startswith((" ", "\t")):
                break
            if stripped:
                last = end
            end += 1
        # Comments or blank lines right after the block belong to what follows.
        out = lines[:start] + block + lines[last + 1:]
    return newline.join(out) + newline


def weights_diff(declared: dict[str, str], local: dict[str, LocalWeight]) -> list[str]:
    problems = []
    for path in sorted(set(local) - set(declared)):
        problems.append(f"weights/{path} has no hash in agent.yaml")
    for path in sorted(set(declared) - set(local)):
        problems.append(f"weights/{path} is listed in agent.yaml but missing")
    for path in sorted(set(declared) & set(local)):
        if declared[path] != local[path].sha256:
            problems.append(f"sha256 mismatch for weights/{path}")
    return problems


# ---------------------------------------------------------------- the bundle

def bundle_files(root: Path) -> tuple[list[tuple[str, Path]], list[str], list[str]]:
    """(archive path, file) for the bundle, the problems that stop a submission, and what was left out."""
    files, problems, skipped = [], [], []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        parts = rel.parts
        if parts[0] == WEIGHTS_DIR or path.is_dir():
            continue
        name = rel.as_posix()
        if len(parts) == 1 and (name.startswith(".") or (name != AGENT_YAML and not name.upper().startswith(
                ROOT_FILE_PREFIXES))):
            skipped.append(name)
            continue
        if len(parts) > 1 and (parts[0] not in ROOT_DIRS):
            if parts[0] not in IGNORED_DIRS and not parts[0].startswith("."):
                skipped.append(name)
            continue
        if any(p in IGNORED_DIRS for p in parts) or any(fnmatch(parts[-1], pat) for pat in BUNDLE_JUNK):
            continue
        if path.is_symlink():
            problems.append(f"{name}: symlinks are not allowed in the bundle")
            continue
        problem = bundle_entry_problem(name)
        if problem:
            problems.append(problem)
            continue
        size = path.stat().st_size
        if size > BUNDLE_MAX_FILE_BYTES:
            problems.append(f"{name}: {size} bytes exceeds the per-file limit of {BUNDLE_MAX_FILE_BYTES}")
        files.append((name, path))
    names = [n for n, _ in files]
    lowered = [n.lower() for n in names]
    if len(set(lowered)) != len(lowered):
        problems.append("two bundle files differ only by case")
    if AGENT_YAML not in names:
        problems.append(f"missing {AGENT_YAML}")
    for required in REQUIRED_DIRS:
        if not any(n.startswith(required + "/") for n in names):
            problems.append(f"{required}/ must hold at least one file")
    if len(files) > BUNDLE_MAX_FILES:
        problems.append(f"{len(files)} bundle files exceeds the limit of {BUNDLE_MAX_FILES}")
    total = sum(p.stat().st_size for _, p in files)
    if total > BUNDLE_MAX_BYTES:
        problems.append(f"the bundle holds {total} bytes; the limit is {BUNDLE_MAX_BYTES}")
    return files, problems, skipped


def write_bundle(files: list[tuple[str, Path]], out: Path) -> tuple[str, int]:
    """Write the deterministic ZIP. Returns its sha256 and size."""
    with out.open("wb") as fh:
        protocol.write_bundle_zip(fh, files)
    digest = hashlib.sha256()
    with out.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest(), out.stat().st_size


@dataclass
class Report:
    config: dict
    agent_text: str
    local: dict[str, LocalWeight]
    bundle: list[tuple[str, Path]]
    problems: list[str]
    skipped: list[str]


def check(root: Path, *, hash_weights_too: bool = True,
          progress: Callable[[str, int, int], None] = lambda path, done, total: None) -> Report:
    """Every offline check of a submission folder. Problems are collected, not raised."""
    problems: list[str] = []
    try:
        text, config = read_agent(root)
    except AgentError as exc:
        text, config = "", {}
        problems += exc.problems
    if config:
        problems += schema_problems(config)
    local: dict[str, LocalWeight] = {}
    files, weight_problems = weight_files(root)
    problems += weight_problems
    if hash_weights_too and not weight_problems:
        local = hash_weights(root, progress)
        if config and isinstance(config.get("weights"), dict):
            problems += weights_diff(declared_weights(config), local)
    bundle, bundle_problems, skipped = bundle_files(root)
    return Report(config, text, local, bundle, problems + bundle_problems, skipped)
