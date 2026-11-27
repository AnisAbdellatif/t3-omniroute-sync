"""`doctor`: check every link in the chain (T3 settings → config → OmniRoute → quota → service →
endpoint) and say how to fix what's broken."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Tuple

from .common import DEFAULT_TOKEN_FILE, INSTANCE_ID, OmniRouteError, T3_SETTINGS_PATH
from .ui import dim, green, red, yellow
from .omniroute import fetch_models, fetch_quota
from .naming import build_entries
from .files import read_json
from .config import load_config, resolve_server, select_models
from .quota import map_quota
from .service import service_state


def endpoint_url(cfg: Dict[str, Any]) -> str:
    bind = cfg["daemon"]["bind"]
    return f"http://{'127.0.0.1' if bind in ('0.0.0.0', '') else bind}:{int(cfg['daemon']['port'])}/quota"


def token_command(path: str = DEFAULT_TOKEN_FILE) -> str:
    return f'type "{path}"' if sys.platform == "win32" else f"cat {path}"


def probe_endpoint(cfg: Dict[str, Any], token_file: str = DEFAULT_TOKEN_FILE, timeout: float = 5) -> Tuple[bool, str]:
    """Ask the local quota endpoint the way T3 does. (ok, what happened)."""
    try:
        with open(token_file, encoding="utf-8") as f:
            token = f.read().strip()
    except OSError:
        return False, "no token yet (the daemon creates it on first start)"
    req = urllib.request.Request(endpoint_url(cfg), headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        n, w = len(data["accounts"]), sum(len(a["windows"]) for a in data["accounts"])
        return True, f"answering: {n} account{'s' * (n != 1)}, {w} window{'s' * (w != 1)}"
    except urllib.error.HTTPError as e:
        why = {401: "rejected the token (another daemon or an old token file?)",
               503: "no fresh quota data (check the quota key with `doctor`)"}
        return False, f"HTTP {e.code}: {why.get(e.code, 'unexpected')}"
    except (urllib.error.URLError, OSError) as e:
        return False, f"not answering ({getattr(e, 'reason', e)}): is the daemon running?"
    except (ValueError, KeyError, TypeError):
        return False, "answered something that isn't T3 quota JSON"


def run_checks() -> List[Tuple[str, str, str]]:
    """(level, what, how to fix) with level ok / warn / fail. Stops early when later checks can't work."""
    out: List[Tuple[str, str, str]] = []
    add = lambda level, what, fix="": out.append((level, what, fix))

    if not os.path.exists(T3_SETTINGS_PATH):
        add("fail", f"T3 settings not found at {T3_SETTINGS_PATH}", "Open T3 Code once, then run the wizard: t3-omniroute-sync")
        return out
    real = os.path.realpath(T3_SETTINGS_PATH)
    add("ok", f"T3 settings: {T3_SETTINGS_PATH}" + (f" → {real} (symlink)" if real != os.path.abspath(T3_SETTINGS_PATH) else ""))
    inst = read_json(T3_SETTINGS_PATH).get("providerInstances", {}).get(INSTANCE_ID)
    if not isinstance(inst, dict):
        add("fail", "No Omniroute provider in T3", "Run the wizard: t3-omniroute-sync")
        return out
    add("ok", f"Omniroute provider in T3: {len(inst.get('config', {}).get('customModels', []))} models")

    try:
        cfg = load_config()
    except OmniRouteError as e:
        add("fail", str(e), "Fix the file, or edit it with: t3-omniroute-sync config")
        return out
    resolved = copy.deepcopy(cfg)
    resolve_server(resolved)
    srv = resolved["server"]
    if not srv["key"]:
        add("fail", "No OmniRoute API key", "Set it with: t3-omniroute-sync config")
        return out
    try:
        ids = fetch_models(srv["url"], srv["key"], timeout=8)
    except OmniRouteError as e:
        add("fail", str(e), "Check the server address and key: t3-omniroute-sync config")
        return out
    add("ok", f"OmniRoute at {srv['url']}: {len(ids)} models")
    picked = select_models(ids, cfg["models"])
    n = len(build_entries(picked, set(ids), cfg["naming"]["style"], group=cfg["naming"]["groupReasoning"]))
    add("ok" if picked else "warn", f"Your rules import {n} model{'s' * (n != 1)} ({len(picked)} ids before grouping reasoning levels)",
        "" if picked else "Loosen the include/exclude rules: t3-omniroute-sync config")
    try:
        accounts = map_quota(fetch_quota(srv["url"], srv["quotaKey"], timeout=8))["accounts"]
        add("ok" if accounts else "warn", f"Quota: {len(accounts)} account{'s' * (len(accounts) != 1)} with known limits",
            "" if accounts else "OmniRoute reports no limits yet; T3's Limits tab will be empty")
    except OmniRouteError as e:
        add("fail", f"Quota: {e}", "Put a manage-scope key in the quota key field: t3-omniroute-sync config")

    running, desc = service_state()
    add("ok" if running else "warn", f"Service: {desc}", "" if running else "Install and start it: t3-omniroute-sync install-service --start")
    ok, msg = probe_endpoint(cfg)
    add("ok" if ok else "warn", f"Endpoint {endpoint_url(cfg)}: {msg}",
        f"In T3: Settings → Providers → Usage providers → Add HTTP source, with this URL and the token from `{token_command()}`"
        if ok else "")
    return out


def cmd_doctor(args: argparse.Namespace) -> int:
    marks = {"ok": green("✓"), "warn": yellow("!"), "fail": red("✗")}
    checks = run_checks()
    for level, what, fix in checks:
        print(f"  {marks[level]} {what}")
        if fix:
            print(dim(f"      {fix}"))
    return 1 if any(level == "fail" for level, _, _ in checks) else 0
