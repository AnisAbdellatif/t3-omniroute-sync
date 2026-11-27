"""The daemon's config file (~/.config/t3-omniroute-sync/daemon.json) and model rules."""
from __future__ import annotations

import argparse
import copy
import fnmatch
import os
import threading
from typing import Any, Dict, List, Optional

from .common import CONFIG_DIR, DAEMON_CONFIG, DEFAULT_HOME_PATH, DEFAULT_PORT, DEFAULT_QUOTA_PORT, OmniRouteError, TAG_STYLES, log
from .omniroute import normalize_url
from .naming import provider_of
from .files import read_json, saved_connection, write_json_atomic


CONFIG_DEFAULTS: Dict[str, Any] = {
    "server": {"url": "", "key": "", "quotaKey": ""},  # empty: T3 settings / Claude folder / OMNIROUTE_API_KEY
    "homePath": DEFAULT_HOME_PATH,
    "models": {"providers": [], "include": ["*claude*"], "exclude": [], "pinned": []},
    "naming": {"style": "prefix", "groupReasoning": True},
    "daemon": {"intervalModels": 600, "intervalQuota": 60, "port": DEFAULT_QUOTA_PORT, "bind": "127.0.0.1"},
}


def split_list(raw: Optional[str]) -> List[str]:
    return [x.strip() for x in raw.split(",") if x.strip()] if raw else []


def matches_any(model_id: str, patterns: List[str]) -> bool:
    """Shell-style wildcards over the whole id, case-insensitive: 'antigravity/claude-*', '*-preview*'."""
    return any(fnmatch.fnmatchcase(model_id.lower(), p.lower()) for p in patterns)


def select_models(ids: List[str], rules: Dict[str, Any]) -> List[str]:
    """Pinned ids always; others if their provider is listed (or none are) and they match
    include but not exclude."""
    providers, pinned = set(rules["providers"]), set(rules["pinned"])
    return [m for m in ids if m in pinned or ((not providers or provider_of(m) in providers)
            and matches_any(m, rules["include"]) and not matches_any(m, rules["exclude"]))]


def load_config() -> Dict[str, Any]:
    """The config file over the defaults. Raises OmniRouteError if it's malformed."""
    raw = read_json(DAEMON_CONFIG)
    cfg = copy.deepcopy(CONFIG_DEFAULTS)
    for section, value in raw.items():
        if isinstance(cfg.get(section), dict):
            if not isinstance(value, dict):
                raise OmniRouteError(f"{DAEMON_CONFIG}: '{section}' must be an object.")
            cfg[section].update(value)
        else:
            cfg[section] = value
    bad = [f"models.{k}" for k, v in cfg["models"].items() if not (isinstance(v, list) and all(isinstance(x, str) for x in v))]
    bad += [f"daemon.{k}" for k, v in cfg["daemon"].items() if k != "bind" and not (isinstance(v, (int, float)) and v > 0)]
    if bad:
        raise OmniRouteError(f"{DAEMON_CONFIG}: {', '.join(bad)} has the wrong type (lists of strings / positive numbers).")
    if cfg["naming"]["style"] not in TAG_STYLES:
        raise OmniRouteError(f"{DAEMON_CONFIG}: naming.style must be one of {', '.join(TAG_STYLES)}.")
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    write_json_atomic(DAEMON_CONFIG, cfg, mode=0o600)  # may hold OmniRoute keys


def resolve_server(cfg: Dict[str, Any]) -> None:
    """Fill an empty url/key/quotaKey (in place) from what the wizard saved."""
    srv = cfg["server"]
    saved_url, saved_key = saved_connection(cfg["homePath"])
    srv["url"] = normalize_url(srv["url"] or saved_url or f"http://localhost:{DEFAULT_PORT}")
    srv["key"] = srv["key"] or saved_key
    srv["quotaKey"] = srv["quotaKey"] or srv["key"]


def daemon_config(args: argparse.Namespace) -> Dict[str, Any]:
    """The config with command-line flags applied (in memory only) and the server/key resolved."""
    cfg = load_config()
    srv, rules = cfg["server"], cfg["models"]
    srv["url"] = args.url or srv["url"]
    srv["key"] = args.key or srv["key"]
    if args.providers:
        rules["providers"] = split_list(args.providers)
    if args.models or args.all:
        rules["include"] = ["*"] if args.all else split_list(args.models)
    if args.source_tag:
        cfg["naming"]["style"] = args.source_tag
    if args.no_group:
        cfg["naming"]["groupReasoning"] = False
    resolve_server(cfg)
    if not srv["key"]:
        raise OmniRouteError(f"No OmniRoute key: set server.key in {DAEMON_CONFIG}, run the wizard, or export OMNIROUTE_API_KEY.")
    return cfg


_reload_lock = threading.Lock()


def reload_config(args: argparse.Namespace, current: Dict[str, Any]) -> Dict[str, Any]:
    """Re-read the config each cycle; if it's broken (e.g. half-saved) keep the previous one.
    Both loops call this, so it logs each change once."""
    with _reload_lock:
        try:
            cfg = daemon_config(args)
        except OmniRouteError as e:
            if str(e) != current.get("error"):
                log.warning("config: %s (keeping the previous config)", e)
            current["error"] = str(e)
            return current["cfg"]
        current["error"] = None
        if cfg != current["cfg"]:
            log.info("config: reloaded")
            current["cfg"] = cfg
        return cfg
