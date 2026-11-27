"""`daemon`: keep customModels fresh and serve quota to T3 Code."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from .common import DAEMON_CONFIG, INSTANCE_ID, OmniRouteError, T3_SETTINGS_PATH, log
from .omniroute import fetch_models, fetch_quota
from .naming import build_entries
from .files import backup_file, read_json, write_json_atomic
from .config import daemon_config, reload_config, select_models
from .quota import load_or_create_token, make_quota_handler, map_quota, refresh_quota


def sync_models(cfg: Dict[str, Any], dry_run: bool = False) -> List[str]:
    """Re-sync customModels from the live catalog. Returns the change lines ([] = nothing to do).
    Raises OmniRouteError (and writes nothing) if OmniRoute fails or the rules match nothing."""
    ids = fetch_models(cfg["server"]["url"], cfg["server"]["key"])
    picked = select_models(ids, cfg["models"])
    if not picked:
        raise OmniRouteError("The rules match 0 models; keeping the current list.")
    entries = build_entries(picked, set(ids), cfg["naming"]["style"], group=cfg["naming"]["groupReasoning"])

    settings = read_json(T3_SETTINGS_PATH)  # re-read right before writing: T3 rewrites this file too
    inst = settings.get("providerInstances", {}).get(INSTANCE_ID)
    if not isinstance(inst, dict):
        raise OmniRouteError("No Omniroute provider in T3 settings yet. Run the wizard first: python3 sync.py")
    old = inst.get("config", {}).get("customModels", [])
    if old == entries:
        return []
    before = {e.get("slug"): e for e in old if isinstance(e, dict)}
    after = {e["slug"]: e for e in entries}
    changes = ([f"+ {s}" for s in after if s not in before] + [f"- {s}" for s in before if s not in after]
               + [f"~ {s}" for s in after if s in before and before[s] != after[s]]) or ["~ order"]
    if not dry_run:
        backup_file(T3_SETTINGS_PATH)  # copies the content; backups stay next to the (maybe symlinked) path
        inst.setdefault("config", {})["customModels"] = entries  # the only key the daemon touches
        write_json_atomic(T3_SETTINGS_PATH, settings)
    return changes


def _every(interval_of, fn, stop: threading.Event, wake: threading.Event) -> None:
    while not stop.is_set():
        try:
            fn()
        except Exception as e:  # keep looping; the next cycle may succeed
            log.warning("%s", e)
        wake.wait(interval_of())  # SIGHUP sets `wake` to run the next cycle now
        wake.clear()


CONFIG_POLL = 2.0  # seconds


def config_mtime() -> Optional[int]:
    try:
        return os.stat(DAEMON_CONFIG).st_mtime_ns
    except OSError:
        return None


def cmd_daemon(args: argparse.Namespace) -> int:
    """Reads the config every cycle and never writes it: the wizard/TUI own it (flags apply in memory only)."""
    fmt = "%(asctime)s %(levelname)s %(message)s"
    if args.log_file:  # Windows' pythonw has no stderr
        os.makedirs(os.path.dirname(os.path.abspath(args.log_file)), exist_ok=True)
        logging.basicConfig(filename=args.log_file, level=logging.INFO, format=fmt)
    else:
        logging.basicConfig(stream=sys.stderr, level=logging.INFO, format=fmt)
    current = {"cfg": daemon_config(args)}  # a broken config at startup is fatal; later it's kept

    def models_cycle() -> None:
        try:
            changes = sync_models(reload_config(args, current), args.dry_run)
        except OmniRouteError as e:
            log.warning("models: %s (keeping the current list)", e)
            return
        if changes:
            log.info("models: %s %d change(s): %s", "would apply" if args.dry_run else "applied",
                     len(changes), ", ".join(changes))
        else:
            log.info("models: up to date")

    if args.once:
        models_cycle()
        srv = current["cfg"]["server"]
        try:
            print(json.dumps(map_quota(fetch_quota(srv["url"], srv["quotaKey"])), indent=2))
        except OmniRouteError as e:
            log.warning("quota: %s", e)
        return 0

    def quota_cycle() -> None:
        srv = reload_config(args, current)["server"]
        refresh_quota(cache, srv["url"], srv["quotaKey"])

    dcfg = current["cfg"]["daemon"]  # port/bind need a restart; intervals and rules are re-read
    bind, port = args.bind or dcfg["bind"], args.port or int(dcfg["port"])
    token, created = load_or_create_token(args.token_file)
    cache = SimpleNamespace(data=None, raw={}, at=0.0, error="", hub_seen=-1e9, refresh=SimpleNamespace(at=-1e9))
    server = ThreadingHTTPServer((bind, port), make_quota_handler(cache, token))
    endpoint = f"http://{bind}:{server.server_address[1]}/quota"
    log.info("quota endpoint: %s (token file %s)", endpoint, args.token_file)
    if created:  # the token goes to a terminal only, never into a service log
        shown = token if sys.stdout is not None and sys.stdout.isatty() else f"(see {args.token_file})"
        print(f"\nAdd this in T3 Code → Settings → Providers → Usage providers → Add HTTP source:\n"
              f"  URL:   {endpoint}\n  Token: {shown}\n", flush=True)
    stop, wakes = threading.Event(), [threading.Event(), threading.Event()]

    def on_stop(*_: Any) -> None:
        stop.set()
        for w in wakes:
            w.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, on_stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, lambda *_: [w.set() for w in wakes])
    def watch_config() -> None:  # a saved config applies within seconds (and works where SIGHUP doesn't exist)
        last = config_mtime()
        while not stop.wait(CONFIG_POLL):
            now = config_mtime()
            if now != last:
                last = now
                for w in wakes:
                    w.set()

    interval = lambda flag, key: (lambda: flag or current["cfg"]["daemon"][key])
    threads = [threading.Thread(target=server.serve_forever, daemon=True),
               threading.Thread(target=_every, args=(interval(args.interval_models, "intervalModels"), models_cycle, stop, wakes[0]), daemon=True),
               threading.Thread(target=_every, args=(interval(args.interval_quota, "intervalQuota"), quota_cycle, stop, wakes[1]), daemon=True),
               threading.Thread(target=watch_config, daemon=True)]
    for t in threads:
        t.start()
    while not stop.wait(1):
        pass
    log.info("shutting down")
    server.shutdown()
    server.server_close()
    return 0
