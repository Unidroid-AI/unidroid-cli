"""Local credentials and paths (~/.unidroid)."""

from __future__ import annotations

import json
import os
import subprocess
import warnings
from pathlib import Path

DEFAULT_API_URL = "https://api.unidroid.ai"


def home() -> Path:
    return Path(os.environ.get("UNIDROID_HOME", Path.home() / ".unidroid"))


def credentials_path() -> Path:
    return home() / "credentials.json"


def load_credentials() -> dict:
    path = credentials_path()
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _restrict_to_current_user(path: Path) -> bool:
    """Make ``path`` readable by the current user only. Returns False when that could not be done."""
    if os.name != "nt":
        try:
            path.chmod(0o600)
            return True
        except OSError:
            return False
    user = os.environ.get("USERNAME")
    if not user:
        return False
    domain = os.environ.get("USERDOMAIN")
    account = f"{domain}\\{user}" if domain else user
    try:
        done = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{account}:F"],
                              capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def save_credentials(data: dict) -> Path:
    """Write credentials.json through a private temp file and an atomic replace, so a crash never leaves a
    half-written file and the key is never readable by others, even briefly."""
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        if not _restrict_to_current_user(tmp):
            warnings.warn(f"could not restrict {path} to your user; check its permissions", stacklevel=2)
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def clear_credentials() -> None:
    credentials_path().unlink(missing_ok=True)


def api_url(override: str | None = None) -> str:
    return (override or os.environ.get("UNIDROID_API_URL") or load_credentials().get("api_url")
            or DEFAULT_API_URL).rstrip("/")


def api_key(override: str | None = None) -> str | None:
    return override or os.environ.get("UNIDROID_API_KEY") or load_credentials().get("api_key")


def bench_cache_dir(override: str | None = None) -> Path:
    return Path(override or os.environ.get("UNIDROID_CACHE_DIR") or home() / "bench-cache")
