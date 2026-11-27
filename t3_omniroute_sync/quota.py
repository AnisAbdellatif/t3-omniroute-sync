"""OmniRoute quota -> T3 Code HTTP quota source: mapping, cache and local endpoint."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from typing import Any, Dict, Tuple

from .common import INSTANCE_ID, OmniRouteError, QUOTA_STALE_AFTER, log
from .omniroute import fetch_quota
from .naming import provider_label


def map_quota(data: Dict[str, Any]) -> Dict[str, Any]:
    """OmniRoute /api/usage/quota -> T3 Code HTTP quota source (version 1).
    shortcut: /quota carries no window type, so every window is kind "other"; map
    /api/usage/provider-limits instead if session/weekly windows are wanted."""
    accounts = []
    for p in data.get("providers", []):
        if not isinstance(p, dict) or not isinstance(p.get("percentRemaining"), (int, float)):
            continue  # null = unknown, not "100% remaining"
        provider = str(p.get("provider") or "unknown")
        name = str(p.get("name") or provider)
        window: Dict[str, Any] = {"id": "quota", "kind": "other", "label": "Quota",
                                  "usedPercent": max(0.0, min(100.0, 100.0 - float(p["percentRemaining"])))}
        if p.get("resetAt"):
            window["resetsAt"] = str(p["resetAt"])
        label = provider_label(provider)
        accounts.append({"id": str(p.get("connectionId") or provider),
                         "label": label if name in (provider, label) else f"{label} · {name}",
                         "providerInstanceId": INSTANCE_ID, "windows": [window]})
    return {"version": 1, "accounts": accounts}


def load_or_create_token(path: str) -> Tuple[str, bool]:
    """(token, created). The token guards the local quota endpoint; the file is mode 600."""
    try:
        with open(path, encoding="utf-8") as f:
            token = f.read().strip()
        if token:
            return token, False
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    return token, True


def make_quota_handler(cache: SimpleNamespace, token: str, stale_after: float = QUOTA_STALE_AFTER):
    expected = f"Bearer {token}".encode()

    class QuotaHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # serves only the cache; OmniRoute is never called here (T3 times out at 10s)
            if self.path.split("?", 1)[0].rstrip("/") != "/quota":
                return self._send(404, {"error": "not found"})
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode("utf-8", "replace"), expected):
                return self._send(401, {"error": "unauthorized"})
            data, at = cache.data, cache.at
            if data is None or time.monotonic() - at > stale_after:
                return self._send(503, {"error": "quota data unavailable or stale"})
            self._send(200, data)

        def _send(self, code: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *a: Any) -> None:  # request line only, never headers
            log.debug("quota endpoint: " + fmt, *a)

    return QuotaHandler


def refresh_quota(cache: SimpleNamespace, url: str, key: str) -> None:
    """Refresh the cache; on failure keep the last good data. Logs only when the state changes."""
    try:
        cache.data, cache.at, err = map_quota(fetch_quota(url, key)), time.monotonic(), None
    except OmniRouteError as e:
        err = str(e)
    if err != cache.error:
        if err:
            log.warning("quota: %s (serving last good data, if any)", err)
        else:
            log.info("quota: OK, %d account(s)", len(cache.data["accounts"]))
        cache.error = err
