"""`daemon`: keep customModels fresh and serve quota; `install-service`."""
from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import shutil
import signal
import sys
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List
from xml.sax.saxutils import escape as xml_escape

from .common import DAEMON_CONFIG, INSTANCE_ID, OmniRouteError, T3_SETTINGS_PATH, log
from .ui import green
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


def cmd_daemon(args: argparse.Namespace) -> int:
    """Reads the config every cycle and never writes it: the wizard/TUI own it (flags apply in memory only)."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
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
    cache = SimpleNamespace(data=None, at=0.0, error="")
    server = ThreadingHTTPServer((bind, port), make_quota_handler(cache, token))
    endpoint = f"http://{bind}:{server.server_address[1]}/quota"
    log.info("quota endpoint: %s (token file %s)", endpoint, args.token_file)
    if created:  # the token goes to a terminal only, never into a service log
        shown = token if sys.stdout.isatty() else f"(see {args.token_file})"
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
    interval = lambda flag, key: (lambda: flag or current["cfg"]["daemon"][key])
    threads = [threading.Thread(target=server.serve_forever, daemon=True),
               threading.Thread(target=_every, args=(interval(args.interval_models, "intervalModels"), models_cycle, stop, wakes[0]), daemon=True),
               threading.Thread(target=_every, args=(interval(args.interval_quota, "intervalQuota"), quota_cycle, stop, wakes[1]), daemon=True)]
    for t in threads:
        t.start()
    while not stop.wait(1):
        pass
    log.info("shutting down")
    server.shutdown()
    server.server_close()
    return 0


SERVICE_LABEL = "com.github.anisabdellatif.t3-omniroute-sync"


def cmd_install_service(args: argparse.Namespace) -> int:
    """Write a launchd agent (macOS) or systemd user unit (Linux). Does not load it."""
    # The installed command (~/.local/bin/…) survives tool upgrades; a clone runs its sync.py shim.
    exe = shutil.which("t3-omniroute-sync")
    shim = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sync.py")
    argv = [exe, "daemon"] if exe else [sys.executable, shim, "daemon"]  # everything else comes from the config
    if sys.platform == "darwin":
        path = os.path.expanduser(f"~/Library/LaunchAgents/{SERVICE_LABEL}.plist")
        logf = os.path.expanduser("~/Library/Logs/t3-omniroute-sync.log")
        args_xml = "".join(f"\n    <string>{xml_escape(a)}</string>" for a in argv)
        body = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{SERVICE_LABEL}</string>
  <key>ProgramArguments</key>
  <array>{args_xml}
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{logf}</string>
  <key>StandardErrorPath</key><string>{logf}</string>
</dict>
</plist>
"""
        # bootout first: bootstrapping an already-loaded agent fails with "5: Input/output error"
        start = f"launchctl bootout gui/$(id -u)/{SERVICE_LABEL} 2>/dev/null; launchctl bootstrap gui/$(id -u) {path}"
        reload_cmd = f"launchctl kill HUP gui/$(id -u)/{SERVICE_LABEL}"
    else:
        path = os.path.expanduser("~/.config/systemd/user/t3-omniroute-sync.service")
        body = f"""[Unit]
Description=t3-omniroute-sync daemon (OmniRoute models + quota for T3 Code)
After=network-online.target

[Service]
ExecStart={" ".join(map(shlex.quote, argv))}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""
        start = "systemctl --user daemon-reload && systemctl --user enable --now t3-omniroute-sync"
        reload_cmd = "systemctl --user kill -s HUP t3-omniroute-sync"
    if args.dry_run:
        print(f"# would write {path}\n{body}")
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    print(green(f"  ✓ Wrote {path}"))
    print(f"  The service reads everything from {DAEMON_CONFIG} (run the wizard first).")
    print("  For quota, put a manage-scope OmniRoute key in server.quotaKey there.")
    print(f"  Start it:\n    {start}")
    print(f"  Config edits apply on the next cycle; to apply now:\n    {reload_cmd}")
    return 0
