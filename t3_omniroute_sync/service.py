"""`install-service`: run the daemon at login with the OS's own service manager
(launchd on macOS, systemd --user on Linux, Task Scheduler on Windows)."""
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from .common import DAEMON_CONFIG
from .ui import dim, green, red, yellow

SERVICE_LABEL = "com.github.anisabdellatif.t3-omniroute-sync"  # launchd label
SERVICE_NAME = "t3-omniroute-sync"  # systemd unit / scheduled task name


def _windows_log() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "t3-omniroute-sync", "daemon.log")


def service_argv(platform: str = sys.platform) -> List[str]:
    """The daemon command line the service runs. Everything else comes from the config file."""
    shim = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sync.py")
    if platform == "win32":
        # pythonw: no console window. The installed .exe would open one at every login.
        exe_dir = os.path.dirname(sys.executable)
        pyw = os.path.join(exe_dir, "pythonw.exe") if os.path.exists(os.path.join(exe_dir, "pythonw.exe")) else sys.executable
        run = [pyw, shim] if os.path.exists(shim) else [pyw, "-m", "t3_omniroute_sync"]
        return run + ["daemon", "--log-file", _windows_log()]
    # The installed command (~/.local/bin/…) survives tool upgrades; a clone runs its sync.py shim.
    exe = shutil.which("t3-omniroute-sync")
    return [exe, "daemon"] if exe else [sys.executable, shim, "daemon"]


def has_systemd() -> bool:
    return bool(shutil.which("systemctl")) and os.path.isdir("/run/systemd/system")


def service_plan(platform: str = sys.platform) -> Dict[str, Any]:
    """What install-service does on this OS: the file to write (or None), commands to (re)start
    it, and the same as text to show the user."""
    argv = service_argv(platform)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    if platform == "darwin":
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
  <key>StandardOutPath</key><string>{xml_escape(logf)}</string>
  <key>StandardErrorPath</key><string>{xml_escape(logf)}</string>
</dict>
</plist>
"""
        # bootout first: bootstrapping an already-loaded agent fails with "5: Input/output error"
        start = [["launchctl", "bootout", f"gui/{uid}/{SERVICE_LABEL}"], ["launchctl", "bootstrap", f"gui/{uid}", path]]
        hint = f"launchctl bootout gui/$(id -u)/{SERVICE_LABEL} 2>/dev/null; launchctl bootstrap gui/$(id -u) {shlex.quote(path)}"
        return {"path": path, "body": body, "start": start, "optional": 0, "hint": hint, "logs": logf}
    if platform == "win32":
        tr = subprocess.list2cmdline(argv)
        # shortcut: schtasks /TR is limited to 261 characters; a very deep install path would need an XML task definition
        create = ["schtasks", "/Create", "/TN", SERVICE_NAME, "/SC", "ONLOGON", "/RL", "LIMITED", "/F", "/TR", tr]
        start = [create, ["schtasks", "/End", "/TN", SERVICE_NAME], ["schtasks", "/Run", "/TN", SERVICE_NAME]]
        return {"path": None, "body": tr, "start": start, "optional": 1, "logs": _windows_log(),
                "hint": " && ".join(subprocess.list2cmdline(c) for c in (create, start[2]))}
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
    start = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", SERVICE_NAME],
             ["systemctl", "--user", "restart", SERVICE_NAME]]
    return {"path": path, "body": body, "start": start, "optional": None,
            "hint": f"systemctl --user daemon-reload && systemctl --user enable {SERVICE_NAME} && systemctl --user restart {SERVICE_NAME}",
            "logs": f"journalctl --user -u {SERVICE_NAME}"}


def _run(cmd: List[str], timeout: float = 10) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


def service_state(platform: str = sys.platform) -> Tuple[Optional[bool], str]:
    """(running, description). running is None when it can't be told."""
    if platform == "darwin":
        code, out = _run(["launchctl", "print", f"gui/{os.getuid()}/{SERVICE_LABEL}"])
        if code != 0:
            return False, "not loaded"
        return ("state = running" in out), ("running" if "state = running" in out else "loaded but not running")
    if platform == "win32":
        code, out = _run(["schtasks", "/Query", "/TN", SERVICE_NAME, "/FO", "LIST"])
        if code != 0:
            return False, "not installed"
        return ("Running" in out), ("running" if "Running" in out else "installed, not running")
    if not shutil.which("systemctl"):
        return None, "no systemd: check it with your own process manager"
    code, out = _run(["systemctl", "--user", "is-active", SERVICE_NAME])
    state = out.strip().splitlines()[0] if out.strip() else "unknown"
    return state == "active", ("running" if state == "active" else state)


GIT_FILTER_KEY = "filter.t3models.clean"


def ensure_git_filter() -> None:
    """Define the `t3models` clean filter in the global git config, so every clone whose
    .gitattributes opts in works with no per-clone setup. Repos that don't opt in are unaffected.
    Leaves a working value alone (the CLI and the service may resolve the command differently)."""
    code, cur = _run(["git", "config", "--global", "--get", GIT_FILTER_KEY], timeout=5)
    if code == 127:  # no git
        return
    try:
        works = code == 0 and bool(shutil.which(shlex.split(cur.strip())[0]))
    except (ValueError, IndexError):
        works = False
    if not works:
        _run(["git", "config", "--global", GIT_FILTER_KEY, shlex.join(service_argv("linux")[:-1] + ["git-filter"])], timeout=5)


def start_service(plan: Dict[str, Any], retries: int = 5) -> Tuple[bool, str]:
    """Run the plan's (re)start commands. Command `optional` may fail (stopping what isn't running)."""
    for i, cmd in enumerate(plan["start"]):
        for attempt in range(retries):  # launchd unloads asynchronously: bootstrap can fail right after bootout
            code, out = _run(cmd, timeout=30)
            if code == 0 or i == plan["optional"]:
                break
            time.sleep(1)
        if code != 0 and i != plan["optional"]:
            return False, f"`{subprocess.list2cmdline(cmd) if sys.platform == 'win32' else shlex.join(cmd)}` failed: {out.strip()[:300]}"
    return True, ""


def cmd_install_service(args: argparse.Namespace) -> int:
    """Write the service for this OS; with --start, also (re)start it."""
    if sys.platform not in ("darwin", "win32") and not has_systemd():
        argv = " ".join(map(shlex.quote, service_argv()))
        print(yellow("  No systemd user session here (container, WSL1, non-systemd distro), so there's no unit to install."))
        print("  Start the daemon from your own startup mechanism instead, e.g. a crontab line:")
        print(f"    @reboot {argv} >> ~/.local/state/t3-omniroute-sync.log 2>&1")
        return 1
    plan = service_plan()
    if args.dry_run:
        print(f"# would write {plan['path']}\n{plan['body']}" if plan["path"] else f"# would run:\n{plan['hint']}")
        return 0
    if plan["path"]:
        os.makedirs(os.path.dirname(plan["path"]), exist_ok=True)
        with open(plan["path"], "w", encoding="utf-8") as f:
            f.write(plan["body"])
        print(green(f"  ✓ Wrote {plan['path']}"))
    print(dim(f"  The service runs `daemon`, which reads everything from {DAEMON_CONFIG}. Edits apply within seconds."))
    if args.start or not plan["path"]:  # Windows: creating the task *is* the install
        ok, err = start_service(plan)
        if not ok:
            print(red(f"  ✗ {err}"))
            return 1
        print(green("  ✓ Service started") + dim(f" (logs: {plan['logs']})"))
        print("  Check everything with: t3-omniroute-sync doctor")
    else:
        print(f"  Start it (or re-run with --start):\n    {plan['hint']}")
    return 0
