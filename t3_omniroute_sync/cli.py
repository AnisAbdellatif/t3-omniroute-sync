"""Command-line entry point."""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional

from . import __version__

from .common import DAEMON_CONFIG, DEFAULT_HOME_PATH, DEFAULT_QUOTA_PORT, DEFAULT_TOKEN_FILE, OmniRouteError, TAG_STYLES, UserAbort
from .ui import red, yellow
from .daemon import cmd_daemon
from .doctor import cmd_doctor
from .files import strip_generated_models
from .service import cmd_install_service, ensure_git_filter
from .tui import cmd_config
from .wizard import cmd_link, cmd_setup, cmd_status


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Set up OmniRoute as a provider in T3 Code. Run with no options for the guided wizard. "
                    f"The daemon reads its rules from {DAEMON_CONFIG}; flags given to it apply to that run only.",
        epilog="Commands: 'config' edits the daemon's config in a full-screen editor; 'daemon' keeps the model list fresh and serves OmniRoute quota to T3 Code; "
               "'install-service' runs it at login (launchd / systemd / Task Scheduler; --start starts it now); "
               "'doctor' checks the whole setup; 'git-filter' is a git clean filter for a T3 settings.json kept in a repo.")
    p.add_argument("command", nargs="?", choices=["config", "daemon", "install-service", "doctor", "git-filter"], help="Run without a command for the wizard")
    p.add_argument("--url", help="OmniRoute address (skips the question's default)")
    p.add_argument("--key", help="OmniRoute API key (or set OMNIROUTE_API_KEY)")
    p.add_argument("--home-path", default=DEFAULT_HOME_PATH, help=f"Claude config folder (default {DEFAULT_HOME_PATH})")
    p.add_argument("--providers", help="Comma-separated provider ids to include, e.g. antigravity,claude")
    p.add_argument("--models", help="Comma-separated wildcards of model ids to include, e.g. 'antigravity/claude-*' (default: *claude*)")
    p.add_argument("--all", action="store_true", help="Include every model of the chosen providers")
    p.add_argument("--source-tag", choices=TAG_STYLES, default=None, help="How to label the provider in model names (default: prefix; the wizard asks)")
    p.add_argument("--no-group", action="store_true", help="Don't fold reasoning levels into one model")
    p.add_argument("--no-link", action="store_true", help="Don't link the folder to ~/.claude (skills, plugins, agents, projects, settings, ...)")
    p.add_argument("--link-only", action="store_true", help="Only (re)link the folder to ~/.claude and share settings, then exit")
    p.add_argument("-y", "--yes", action="store_true", help="No questions: use flags/defaults")
    p.add_argument("--dry-run", action="store_true", help="Show what would change, write nothing")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--status", action="store_true", help="Show the current T3 Omniroute setup and exit")
    d = p.add_argument_group("daemon / install-service")
    d.add_argument("--interval-models", type=float, help="Seconds between model re-syncs (config default 600)")
    d.add_argument("--interval-quota", type=float, help="Seconds between quota refreshes (config default 60)")
    d.add_argument("--port", type=int, help=f"Quota endpoint port (config default {DEFAULT_QUOTA_PORT})")
    d.add_argument("--bind", help="Quota endpoint address (config default 127.0.0.1)")
    d.add_argument("--token-file", default=DEFAULT_TOKEN_FILE, help=f"Bearer token for the quota endpoint (default {DEFAULT_TOKEN_FILE})")
    d.add_argument("--log-file", help="daemon: log to this file instead of stderr")
    d.add_argument("--start", action="store_true", help="install-service: also (re)start the service now")
    d.add_argument("--once", action="store_true", help="daemon: sync models once, print the quota JSON, exit")
    args = p.parse_args(argv)
    if os.environ.get("OMNIROUTE_API_KEY") and not args.key:
        args.key = os.environ["OMNIROUTE_API_KEY"]

    os.environ.setdefault("ESCDELAY", "25")
    if args.command != "git-filter" and not args.dry_run:
        ensure_git_filter()
    try:
        if args.command == "config":
            return cmd_config(args)
        if args.command == "daemon":
            return cmd_daemon(args)
        if args.command == "doctor":
            return cmd_doctor(args)
        if args.command == "git-filter":
            sys.stdout.write(strip_generated_models(sys.stdin.read()))
            return 0
        if args.command == "install-service":
            return cmd_install_service(args)
        if args.link_only:
            return cmd_link(args.home_path)
        return cmd_status() if args.status else cmd_setup(args)
    except (UserAbort, KeyboardInterrupt):
        print(yellow("\n  Cancelled — nothing was changed."))
        return 130
    except OmniRouteError as e:
        print(red(f"\n  ✗ {e}"))
        return 1
