"""Local credentials and paths (~/.unidroid)."""

from __future__ import annotations

import json
import os
from pathlib import Path

# DEFAULT_API_URL = "https://api.unidroid.ai"
DEFAULT_API_URL = "http://localhost:8000"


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


def save_credentials(data: dict) -> Path:
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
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
