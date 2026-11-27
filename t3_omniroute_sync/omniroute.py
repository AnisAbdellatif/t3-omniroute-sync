"""Talking to OmniRoute: model catalog and quota."""
from __future__ import annotations

import datetime
import json
import logging
import re
import time
import urllib.request
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from .common import DEFAULT_PORT, OmniRouteError

log = logging.getLogger(__name__)


def normalize_url(raw: str) -> str:
    """'100.1.2.3', 'localhost:20128', 'http://host:20128/v1/' -> 'http://host:20128'."""
    raw = raw.strip().rstrip("/")
    if not raw:
        raise OmniRouteError("The address is empty.")
    had_scheme = "://" in raw
    if not had_scheme:
        raw = "http://" + raw
    raw = re.sub(r"/(v1|api)(/.*)?$", "", raw)
    parsed = urlparse(raw)
    if not parsed.hostname:
        raise OmniRouteError(f"'{raw}' doesn't look like an address.")
    host = parsed.hostname
    looks_local = host == "localhost" or re.fullmatch(r"[\d.]+", host) or ":" in host or "." not in host
    if not had_scheme and parsed.port is None and looks_local:
        raw += f":{DEFAULT_PORT}"
    return raw


def fetch_models(base_url: str, api_key: str, timeout: float = 15.0) -> List[str]:
    """Return the model ids OmniRoute serves (GET /v1/models)."""
    req = urllib.request.Request(
        base_url + "/v1/models",
        headers={"Authorization": f"Bearer {api_key}", "x-api-key": api_key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise OmniRouteError("OmniRoute rejected the API key (HTTP %d). Create/copy a key in the OmniRoute "
                                 "dashboard → API Keys, then try again." % e.code)
        raise OmniRouteError(f"OmniRoute answered with HTTP {e.code}. Is the address correct?")
    except urllib.error.URLError as e:
        raise OmniRouteError(f"Can't reach {base_url} ({e.reason}). Is OmniRoute running, and is the address right?")
    except (TimeoutError, OSError) as e:
        raise OmniRouteError(f"Connection to {base_url} failed: {e}")
    except ValueError:
        raise OmniRouteError(f"{base_url} didn't return JSON — it may not be an OmniRoute server.")

    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise OmniRouteError("Unexpected response from /v1/models.")
    ids = sorted({r["id"] if isinstance(r, dict) else str(r) for r in rows if (isinstance(r, dict) and r.get("id")) or isinstance(r, str)})
    ids = sorted(set(ids) | set(fetch_custom_models(base_url, api_key, timeout)))
    if not ids:
        raise OmniRouteError("OmniRoute returned 0 models. Connect a provider in the OmniRoute dashboard first.")
    return ids


def fetch_custom_models(base_url: str, api_key: str, timeout: float = 15.0) -> List[str]:
    """Models added by hand in the OmniRoute dashboard; /v1/models leaves them out but they are served."""
    req = urllib.request.Request(base_url + "/api/provider-models",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            models = json.loads(resp.read().decode("utf-8", "replace")).get("models") or {}
        return [f"{prov}/{m['id']}" for prov, ms in models.items() for m in ms if isinstance(m, dict) and m.get("id")]
    except urllib.error.HTTPError as e:
        if e.code >= 500:  # transient: returning [] would silently drop the hand-added models
            raise OmniRouteError(f"OmniRoute answered /api/provider-models with HTTP {e.code}.")
        return []  # older OmniRoute or no access: the /v1/models list is still usable
    except (urllib.error.URLError, OSError) as e:
        raise OmniRouteError(f"Connection to {base_url} failed while listing custom models: {getattr(e, 'reason', e)}")
    except (ValueError, AttributeError, TypeError):
        return []


def _get_usage(base_url: str, api_key: str, path: str, timeout: float, method: str = "GET") -> Any:
    req = urllib.request.Request(base_url + path, method=method, data=b"" if method == "POST" else None,
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise OmniRouteError(f"OmniRoute refused {path} (HTTP {e.code}): the quota key needs manage scope. "
                                 "Set server.quotaKey (t3-omniroute-sync config).")
        raise OmniRouteError(f"OmniRoute answered {path} with HTTP {e.code}.")
    except (urllib.error.URLError, OSError) as e:
        raise OmniRouteError(f"Can't reach {base_url} for quota ({getattr(e, 'reason', e)}).")
    except ValueError:
        raise OmniRouteError(f"{path} didn't return JSON.")


REFRESH_EVERY = 300.0  # seconds; a live refresh queries every upstream provider


def _age(iso: Any) -> float:
    """Seconds since an ISO timestamp; inf if missing or unparsable."""
    try:
        return time.time() - datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return float("inf")


def fetch_quota(base_url: str, api_key: str, timeout: float = 15.0, refresh: Optional[SimpleNamespace] = None) -> Dict[str, Any]:
    """{"providers": /api/usage/quota connections, "limits": /api/usage/provider-limits caches by connection id}.
    The connection list is required; the per-window limits are optional (older OmniRoute: {}).
    GET provider-limits only reads OmniRoute's cache. With `refresh` (state holder with .at), a POST first asks
    OmniRoute to re-poll its providers when neither its own scheduler nor we did within REFRESH_EVERY."""
    data = _get_usage(base_url, api_key, "/api/usage/quota", timeout)
    if not isinstance(data, dict) or not isinstance(data.get("providers"), list):
        raise OmniRouteError("Unexpected response from /api/usage/quota.")
    path = "/api/usage/provider-limits"
    try:
        lim = _get_usage(base_url, api_key, path, timeout)
        if refresh is not None and min(_age(lim.get("lastAutoSyncAt")), time.monotonic() - refresh.at) > REFRESH_EVERY:
            refresh.at = time.monotonic()  # also on failure: no retry storm
            try:
                lim = _get_usage(base_url, api_key, path, 120.0, "POST")
            except OmniRouteError as e:
                log.warning("quota: OmniRoute refresh failed (%s); using its cached limits", e)
        caches = lim.get("caches")
    except (OmniRouteError, AttributeError):
        caches = None
    return {"providers": data["providers"], "limits": caches if isinstance(caches, dict) else {}}
