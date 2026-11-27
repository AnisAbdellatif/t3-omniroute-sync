"""OmniRoute quota -> T3 Code HTTP quota source: mapping, cache and local endpoint."""
from __future__ import annotations

import datetime
import hmac
import json
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from .common import INSTANCE_ID, OmniRouteError, QUOTA_STALE_AFTER, log
from .omniroute import fetch_quota
from .naming import provider_label


WINDOW_KINDS = (("session", "session"), ("5h", "session"), ("week", "weekly"), ("7d", "weekly"), ("month", "monthly"))


KIND_ORDER = {"session": 0, "weekly": 1, "monthly": 2}


def _kind(*hints: Any) -> str:
    text = " ".join(str(h).lower() for h in hints if h)
    return next((kind for word, kind in WINDOW_KINDS if word in text), "other")


def _window(wid: str, label: str, q: Dict[str, Any], kind: str) -> Optional[Dict[str, Any]]:
    """One OmniRoute limit -> a T3 window, or None if it's unlimited or carries no number."""
    if not isinstance(q, dict) or q.get("unlimited"):
        return None
    if isinstance(q.get("remainingPercentage"), (int, float)):
        used = 100.0 - float(q["remainingPercentage"])
    elif isinstance(q.get("used"), (int, float)) and isinstance(q.get("total"), (int, float)) and q["total"] > 0:
        used = 100.0 * q["used"] / q["total"]
    else:
        return None
    w: Dict[str, Any] = {"id": wid, "kind": kind, "label": label, "usedPercent": round(max(0.0, min(100.0, used)), 2)}
    if q.get("resetAt"):
        w["resetsAt"] = str(q["resetAt"])
    return w


def limit_windows(cache: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Windows of one /api/usage/provider-limits entry. Grouped quotas (Antigravity: one window per
    model group, not per model) come from quotaGroups; plain ones (Claude/Codex session + weekly,
    request/token limits) from quotas."""
    out: List[Optional[Dict[str, Any]]] = []
    groups = cache.get("quotaGroups")
    if isinstance(groups, list) and groups:
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("windows"), dict):
                continue
            gname = str(g.get("displayName") or g.get("id") or "Models")
            for wname, q in g["windows"].items():
                out.append(_window(f"{g.get('id')}-{wname}", f"{gname} · {str(wname).title()}", q, _kind(wname, q.get("window"))))
    else:
        for key, q in (cache.get("quotas") or {}).items():
            if not isinstance(q, dict) or q.get("quotaGroupId"):
                continue
            label = str(q.get("displayName") or str(key)[:1].upper() + str(key)[1:].replace("_", " "))
            out.append(_window(str(key), label, q, _kind(key, (q.get("claudeQuota") or {}).get("kind"))))
    return [w for w in out if w]


def map_quota(data: Dict[str, Any], skip: frozenset = frozenset()) -> Dict[str, Any]:
    """OmniRoute quota -> T3 Code HTTP quota source (version 1). One account per live connection
    (from /api/usage/quota); its windows from /api/usage/provider-limits. Cached limits of
    connections that no longer exist are dropped. Unknown (null) numbers are skipped, never shown as 0%."""
    limits = data.get("limits") or {}
    accounts = []
    for p in data.get("providers", []):
        if not isinstance(p, dict):
            continue
        cid = str(p.get("connectionId") or "")
        if p.get("provider") in skip:
            continue
        windows = limit_windows(limits[cid]) if isinstance(limits.get(cid), dict) else []
        if not windows and isinstance(p.get("percentRemaining"), (int, float)):
            windows = [_window("quota", "Quota", {"remainingPercentage": p["percentRemaining"], "resetAt": p.get("resetAt")}, "other")]
        if not windows:
            continue
        provider = str(p.get("provider") or "unknown")
        name = str(p.get("name") or provider)
        label = provider_label(provider)
        accounts.append({"_sort": (label.lower(), name.lower()), "id": cid or provider, "label": label if name in (provider, label) else f"{label} · {name}",
                         "providerInstanceId": INSTANCE_ID, "windows": windows})
    accounts.sort(key=lambda a: a["_sort"])  # grouped by provider, then account name
    for a in accounts:
        del a["_sort"]
        a["windows"].sort(key=lambda w: KIND_ORDER.get(w["kind"], 9))  # stable: keeps OmniRoute order within a kind
    return {"version": 1, "accounts": accounts}


HUB = "/v0/management"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
HUB_PROVIDERS = {"claude", "codex"}  # drivers T3 draws as bar cards when the source is a CLIProxy hub
HUB_SEEN_FOR = 600.0  # seconds a hub fetch hides these providers from the plain /quota list
CODEX_SECONDS = {"session": 5 * 3600, "weekly": 7 * 86400}


def _epoch(iso: Optional[str]) -> Optional[int]:
    try:
        return int(datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def hub_accounts(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Claude/Codex connections as CLIProxy auth files + the upstream usage JSON T3 reads for them,
    by connection id. T3 then draws them with its native bar cards."""
    limits, out = data.get("limits") or {}, {}
    for p in data.get("providers", []):
        provider, cid = (p.get("provider") if isinstance(p, dict) else None), str((p or {}).get("connectionId") or "")
        if provider not in HUB_PROVIDERS or not isinstance(limits.get(cid), dict):
            continue
        by_kind = {w["kind"]: w for w in reversed(limit_windows(limits[cid]))}  # first window of a kind wins
        if provider == "claude":
            pick = lambda w: {"utilization": w["usedPercent"], "resets_at": w.get("resetsAt")} if w else None
            usage = {"five_hour": pick(by_kind.get("session")), "seven_day": pick(by_kind.get("weekly"))}
        else:
            win = lambda k: ({"used_percent": by_kind[k]["usedPercent"], "reset_at": _epoch(by_kind[k].get("resetsAt")),
                              "limit_window_seconds": CODEX_SECONDS[k]} if k in by_kind else None)
            usage = {"plan_type": "plus", "rate_limit": {"primary_window": win("session"), "secondary_window": win("weekly")}}
        out[cid] = {"file": {"id": cid, "auth_index": cid, "provider": provider, "email": str(p.get("name") or provider)},
                    "usage": usage}
    return out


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
            path = self.path.split("?", 1)[0].rstrip("/")
            if path not in ("/quota", HUB + "/auth-files"):
                return self._send(404, {"error": "not found"})
            if not self._ready():
                return
            if path == "/quota":
                hidden = HUB_PROVIDERS if time.monotonic() - cache.hub_seen < HUB_SEEN_FOR else frozenset()
                return self._send(200, map_quota(cache.raw, hidden) if hidden else cache.data)
            cache.hub_seen = time.monotonic()
            self._send(200, {"files": [h["file"] for h in hub_accounts(cache.raw).values()]})

        def do_POST(self) -> None:  # CLIProxy's api-call: T3 asks "GET <upstream usage url> as account X"
            if self.path.split("?", 1)[0].rstrip("/") != HUB + "/api-call":
                return self._send(404, {"error": "not found"})
            if not self._ready():
                return
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                url = str(req.get("url", ""))
            except (ValueError, AttributeError):
                return self._send(400, {"error": "bad request"})
            hub = hub_accounts(cache.raw).get(str(req.get("auth_index")))
            ours = hub and url == (CLAUDE_USAGE_URL if hub["file"]["provider"] == "claude" else CODEX_USAGE_URL)
            self._send(200, {"status_code": 200 if ours else 404, "body": json.dumps(hub["usage"]) if ours else ""})

        def _ready(self) -> bool:
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode("utf-8", "replace"), expected):
                self._send(401, {"error": "unauthorized"})
            elif cache.data is None or time.monotonic() - cache.at > stale_after:
                self._send(503, {"error": "quota data unavailable or stale"})
            else:
                return True
            return False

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
        raw = fetch_quota(url, key, refresh=cache.refresh)
        cache.raw, cache.data, cache.at, err = raw, map_quota(raw), time.monotonic(), None
    except OmniRouteError as e:
        err = str(e)
    if err != cache.error:
        if err:
            log.warning("quota: %s (serving last good data, if any)", err)
        else:
            log.info("quota: OK, %d account(s)", len(cache.data["accounts"]))
        cache.error = err


def _resets_in(iso: str, now: datetime.datetime) -> str:
    try:  # 3.8's fromisoformat doesn't take "Z"
        at = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return f"resets {iso}"
    mins = int((at - now).total_seconds() // 60)
    if mins < 0:
        return "reset due"
    d, h, m = mins // 1440, mins // 60 % 24, mins % 60
    return "resets in " + (f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m")


def quota_lines(data: Dict[str, Any], now: Optional[datetime.datetime] = None, bar: int = 20) -> List[Tuple[str, str]]:
    """T3 quota JSON -> (text, level) lines for a terminal; level is "title", "ok", "warn" (≥75%) or "high" (≥90%)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    lines: List[Tuple[str, str]] = []
    for acc in data.get("accounts", []):
        lines.append((acc["label"], "title"))
        width = max([len(w["label"]) for w in acc["windows"]] + [12])
        for w in acc["windows"]:
            used = float(w["usedPercent"])
            filled = int(round(used / 100 * bar))
            text = f"  {w['label'].ljust(width)}  {'█' * filled}{'░' * (bar - filled)} {used:5.1f}%"
            if w.get("resetsAt"):
                text += f"  {_resets_in(w['resetsAt'], now)}"
            lines.append((text, "high" if used >= 90 else "warn" if used >= 75 else "ok"))
        lines.append(("", "ok"))
    return lines or [("OmniRoute reports no quota windows yet.", "ok")]
