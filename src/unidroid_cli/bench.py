"""What ``udcli bench`` adds to the ``udbench`` package: source labels and EnvHub links."""

from __future__ import annotations

from .http import Api


def source_label(v: dict) -> str:
    """R2, EnvHub <env id>, or an R2 copy of an EnvHub environment. Hidden EnvHub ids are only sent to insiders."""
    source = v.get("source") or {"kind": "hosted"}
    env_id = source.get("envhub_env_id")
    if source.get("kind") == "envhub":
        return f"EnvHub {env_id}" if env_id else "EnvHub"
    return f"R2 (copy of {env_id})" if env_id else "R2"


def link(api: Api, env_id: str, visibility: str) -> dict:
    """Register an EnvHub environment as a benchmark. The server reads its manifest.yaml and pins the sha256."""
    return api.post("/v1/benchmarks/links", json={"envhub_env_id": env_id, "visibility": visibility})
