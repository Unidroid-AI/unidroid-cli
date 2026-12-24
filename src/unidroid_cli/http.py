from __future__ import annotations

import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__, config, protocol

# Tests replace this to route requests to an in-process app.
TRANSPORT: httpx.BaseTransport | None = None


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text or resp.reason_phrase
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, list):  # pydantic validation errors
        return "; ".join(f"{'.'.join(str(x) for x in d.get('loc', []))}: {d.get('msg')}" for d in detail)
    return str(detail)


class Api:
    def __init__(self, api_url: str | None = None, api_key: str | None = None, require_key: bool = True):
        self.base = config.api_url(api_url)
        self.key = config.api_key(api_key)
        if require_key and not self.key:
            raise ApiError(401, "not logged in: pass --api-key, or run `udcli auth login`")
        headers = {"User-Agent": f"udcli/{__version__}"}
        self.client = httpx.Client(base_url=self.base, headers=headers, timeout=60, transport=TRANSPORT)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.pop("headers", None) or {})
        if self.key and "X-Signature" not in headers and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {self.key}"
        try:
            resp = self.client.request(method, path, headers=headers or None, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(0, f"cannot reach {self.base}: {exc}") from exc
        if resp.status_code >= 400:
            raise ApiError(resp.status_code, _detail(resp))
        return resp.json() if resp.content else None

    def signed_request(self, signer: Any, method: str, path: str, payload: Any = None) -> Any:
        """Authenticate with a hotkey signature over method, path, timestamp, nonce and canonical JSON body."""
        body = protocol.canonical_json(payload) if payload is not None else b""
        ts, nonce = int(time.time()), secrets.token_hex(16)
        full_path = urlsplit(self.base).path.rstrip("/") + path
        message = protocol.request_message(method, full_path, ts, nonce, body)
        headers = {
            "X-Hotkey": signer.ss58,
            "X-Timestamp": str(ts),
            "X-Nonce": nonce,
            "X-Signature": signer.sign(message),
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        return self.request(method, path, content=body or None, headers=headers)

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> Any:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        return self.request("DELETE", path, **kwargs)


def raw_client(timeout: float | httpx.Timeout = 600) -> httpx.Client:
    """Client for presigned storage URLs (no Unidroid auth headers)."""
    return httpx.Client(timeout=timeout, transport=TRANSPORT, follow_redirects=True)
