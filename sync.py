#!/usr/bin/env python3
"""
t3-omniroute-sync — set up OmniRoute as a provider in T3 Code.

Just run:   python3 sync.py

The wizard will:
  1. ask for your OmniRoute address and API key
  2. fetch the models your OmniRoute actually serves (live catalog)
  3. let you tick the providers / models you want (arrow keys + space)
  4. create the ~/claude_omniroute folder and register an "Omniroute"
     Claude provider in T3 Code (with a backup of your T3 settings)

Only the Python 3.8+ standard library is used — nothing to install.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import fnmatch
import getpass
import glob
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from xml.sax.saxutils import escape as xml_escape
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:  # curses is missing on some Windows Pythons; we fall back to plain prompts
    import curses
except ImportError:  # pragma: no cover
    curses = None  # type: ignore

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

T3_SETTINGS_PATH = os.path.expanduser("~/.t3/userdata/settings.json")
OMNIROUTE_CLI_CONFIG = os.path.expanduser("~/.omniroute/config.json")
DEFAULT_HOME_PATH = "~/claude_omniroute"
__version__ = "0.4.0"
DEFAULT_PORT = 20128
INSTANCE_ID = "omniroute"
CONFIG_DIR = os.path.join(os.path.expanduser(os.environ.get("XDG_CONFIG_HOME", "~/.config")), "t3-omniroute-sync")
DAEMON_CONFIG = os.path.join(CONFIG_DIR, "daemon.json")
DEFAULT_TOKEN_FILE = os.path.join(CONFIG_DIR, "quota-token")
DEFAULT_QUOTA_PORT = 20130
QUOTA_STALE_AFTER = 600  # seconds; older data gets a 503 so T3 shows a read failure, not stale numbers
DISPLAY_NAME = "Omniroute"

EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra High", "max": "Max"}
PROVIDER_LABELS = {
    "antigravity": "Antigravity", "claude": "Anthropic", "openai": "OpenAI", "gemini": "Gemini",
    "github": "GitHub", "codex": "Codex", "openrouter": "OpenRouter", "deepseek": "DeepSeek",
}
PROVIDER_SHORT = {
    "antigravity": "AG", "claude": "A", "openai": "OAI", "gemini": "G",
    "github": "GH", "codex": "CX", "openrouter": "OR", "deepseek": "DS",
}
TAG_STYLES = ["prefix", "short-prefix", "suffix", "short-suffix", "none"]

# --------------------------------------------------------------------------- #
# Tiny UI helpers
# --------------------------------------------------------------------------- #

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(t: str) -> str: return _c("1", t)
def dim(t: str) -> str: return _c("2", t)
def green(t: str) -> str: return _c("32", t)
def red(t: str) -> str: return _c("31", t)
def cyan(t: str) -> str: return _c("36", t)
def yellow(t: str) -> str: return _c("33", t)


class UserAbort(Exception):
    pass


def step(n: int, total: int, title: str) -> None:
    print(f"\n{cyan(f'Step {n}/{total}')} {bold(title)}")


def ask(question: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"  {question}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise UserAbort()
    return answer or default


def ask_secret(question: str) -> str:
    try:
        return getpass.getpass(f"  {question}: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise UserAbort()


def confirm(question: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    answer = ask(f"{question} ({hint})").lower()
    return default if not answer else answer.startswith("y")


def mask(key: str) -> str:
    return key[:6] + "…" + key[-3:] if len(key) > 12 else "…" * bool(key)


# --------------------------------------------------------------------------- #
# Checklist widget (curses with plain-text fallback)
# --------------------------------------------------------------------------- #

Item = Tuple[str, str, str]  # (key, label, detail)


def checklist(title: str, subtitle: str, items: List[Item], selected: set) -> set:
    """Let the user tick items. Returns the set of selected keys."""
    if not items:
        return set()
    selected = set(selected)
    if curses and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            return curses.wrapper(_curses_checklist, title, subtitle, items, selected)
        except curses.error:
            pass  # terminal too small / unsupported -> plain mode
    return _text_checklist(title, subtitle, items, selected)


def _curses_checklist(stdscr, title, subtitle, items: List[Item], selected: set) -> set:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    cursor, top, query, filtering = 0, 0, "", False

    def visible() -> List[Item]:
        q = query.lower()
        return [it for it in items if q in it[1].lower() or q in it[0].lower()] if q else items

    while True:
        shown = visible()
        cursor = max(0, min(cursor, len(shown) - 1)) if shown else 0
        h, w = stdscr.getmaxyx()
        body_h = max(1, h - 6)
        if cursor < top:
            top = cursor
        if cursor >= top + body_h:
            top = cursor - body_h + 1

        stdscr.erase()
        stdscr.addnstr(0, 0, title, w - 1, curses.A_BOLD)
        stdscr.addnstr(1, 0, subtitle, w - 1, curses.A_DIM)
        flt = f"Filter: {query}{'_' if filtering else ''}" if (query or filtering) else "Press / to search"
        stdscr.addnstr(2, 0, f"{flt}    ({len(selected)} of {len(items)} selected)", w - 1)
        for row, it in enumerate(shown[top: top + body_h]):
            idx = top + row
            box = "[x]" if it[0] in selected else "[ ]"
            line = f" {box} {it[1]}"
            if it[2]:
                line += f"  — {it[2]}"
            attr = curses.A_REVERSE if idx == cursor else curses.A_NORMAL
            stdscr.addnstr(3 + row, 0, line, w - 1, attr)
        if not shown:
            stdscr.addnstr(3, 0, "  (nothing matches your filter)", w - 1, curses.A_DIM)
        stdscr.addnstr(h - 2, 0, "↑/↓ move   SPACE tick   a all   n none   / search   ENTER done   q cancel", w - 1, curses.A_DIM)
        stdscr.refresh()

        key = stdscr.getch()
        if filtering:
            if key in (10, 13, 27):
                filtering = False
                if key == 27:
                    query = ""
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
            elif 32 <= key < 127:
                query += chr(key)
            cursor = top = 0
            continue
        if key in (curses.KEY_UP, ord("k")):
            cursor -= 1
        elif key in (curses.KEY_DOWN, ord("j")):
            cursor += 1
        elif key == curses.KEY_PPAGE:
            cursor -= body_h
        elif key == curses.KEY_NPAGE:
            cursor += body_h
        elif key == curses.KEY_HOME:
            cursor = 0
        elif key == curses.KEY_END:
            cursor = len(shown) - 1
        elif key == ord(" ") and shown:
            selected.symmetric_difference_update({shown[cursor][0]})
            cursor += 1
        elif key == ord("a"):
            selected.update(it[0] for it in shown)
        elif key == ord("n"):
            selected.difference_update(it[0] for it in shown)
        elif key == ord("/"):
            filtering = True
        elif key in (10, 13, curses.KEY_ENTER):
            return selected
        elif key in (ord("q"), 3):
            raise UserAbort()


def _text_checklist(title: str, subtitle: str, items: List[Item], selected: set) -> set:
    print(f"\n  {bold(title)}\n  {dim(subtitle)}")
    while True:
        for i, (key, label, detail) in enumerate(items, 1):
            box = green("[x]") if key in selected else "[ ]"
            print(f"  {i:>3}. {box} {label}" + (dim(f"  — {detail}") if detail else ""))
        reply = ask("Type numbers to toggle (e.g. 1 3 5-8), 'a' = all, 'n' = none, Enter = done").lower()
        if not reply:
            return selected
        if reply == "a":
            selected = {it[0] for it in items}
        elif reply == "n":
            selected = set()
        else:
            for tok in reply.replace(",", " ").split():
                m = re.fullmatch(r"(\d+)(?:-(\d+))?", tok)
                if not m:
                    print(red(f"  Didn't understand '{tok}'"))
                    continue
                lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
                for n in range(lo, hi + 1):
                    if 1 <= n <= len(items):
                        selected.symmetric_difference_update({items[n - 1][0]})


# --------------------------------------------------------------------------- #
# OmniRoute access
# --------------------------------------------------------------------------- #

class OmniRouteError(Exception):
    pass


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


# --------------------------------------------------------------------------- #
# Model naming / grouping
# --------------------------------------------------------------------------- #

def provider_of(model_id: str) -> str:
    return model_id.split("/", 1)[0] if "/" in model_id else "other"


def provider_label(provider: str) -> str:
    return PROVIDER_LABELS.get(provider, provider.replace("-", " ").replace("_", " ").title())


def pretty_name(model_id: str) -> str:
    """'antigravity/claude-sonnet-5-5' -> 'Claude Sonnet 5.5'."""
    raw = model_id.split("/", 1)[-1]
    date = re.search(r"-(\d{4})(\d{2})(\d{2})$", raw)
    date_str = ""
    if date:
        date_str = f" ({date.group(1)}-{date.group(2)}-{date.group(3)})"
        raw = raw[: date.start()]
    raw = re.sub(r"(?<=\D)-(\d+)-(\d+)(?=-|$)", r"-\1.\2", raw)
    words = [w if re.fullmatch(r"\d+(\.\d+)?", w) else w.capitalize() for w in raw.split("-")]
    return " ".join(words) + date_str


def provider_short(provider: str) -> str:
    if provider in PROVIDER_SHORT:
        return PROVIDER_SHORT[provider]
    caps = "".join(c for c in provider_label(provider) if c.isupper())
    return caps if len(caps) >= 2 else provider_label(provider)[:3].upper()


def tagged_name(model_id: str, tag_style: str) -> str:
    base, provider = pretty_name(model_id), provider_of(model_id)
    label, short = provider_label(provider), provider_short(provider)
    return {
        "prefix": f"[{label}] {base}", "short-prefix": f"[{short}] {base}",
        "suffix": f"{base} ({label})", "short-suffix": f"{base} ({short})", "none": base,
    }.get(tag_style, f"[{label}] {base}")


def split_effort(model_id: str) -> Tuple[str, Optional[str]]:
    for eff in EFFORT_ORDER:
        if model_id.endswith("-" + eff):
            return model_id[: -len(eff) - 1], eff
    return model_id, None


def build_entries(selected_ids: List[str], catalog: set, tag_style: str = "prefix", group: bool = True) -> List[Dict[str, Any]]:
    """
    Turn selected model ids into T3 customModels entries.

    Reasoning-effort variants (-low/-medium/-high/...) are folded into ONE entry with a
    "Reasoning" dropdown — but only when the un-suffixed base model really exists in the
    live catalog. Otherwise T3 would send a model name OmniRoute doesn't serve (the
    "not available in the active live catalog" error), so those variants stay separate.
    """
    entries: List[Dict[str, Any]] = []
    done: set = set()
    for mid in sorted(selected_ids):
        if mid in done:
            continue
        base, eff = split_effort(mid)
        if group and base in catalog:
            efforts = sorted(
                {split_effort(s)[1] for s in selected_ids if split_effort(s)[0] == base and split_effort(s)[1]},
                key=EFFORT_ORDER.index,
            )
            done.update(s for s in selected_ids if split_effort(s)[0] == base)
            entry: Dict[str, Any] = {"slug": base, "name": tagged_name(base, tag_style)}
            if efforts:
                default = "medium" if "medium" in efforts else efforts[0]
                entry["capabilities"] = {"optionDescriptors": [{
                    "id": "effort", "label": "Reasoning", "type": "select",
                    "options": [dict({"id": e, "label": EFFORT_LABELS[e]}, **({"isDefault": True} if e == default else {})) for e in efforts],
                }]}
            entries.append(entry)
        else:
            done.add(mid)
            entries.append({"slug": mid, "name": tagged_name(mid, tag_style)})
    return entries


# --------------------------------------------------------------------------- #
# T3 / Claude-home files
# --------------------------------------------------------------------------- #

def read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise OmniRouteError(f"{path} isn't valid JSON ({e}). Fix or remove it, then run this again.")
    if not isinstance(data, dict):
        raise OmniRouteError(f"{path} has an unexpected format (expected a JSON object).")
    return data


def write_json_atomic(path: str, data: Dict[str, Any], mode: Optional[int] = None) -> None:
    path = os.path.realpath(path)  # renaming over a symlink would replace it with a regular file
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        if mode is not None:
            os.chmod(tmp, mode)
        else:
            shutil.copymode(path, tmp) if os.path.exists(path) else None
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def backup_file(path: str, keep: int = 10) -> Optional[str]:
    if not os.path.exists(path):
        return None
    dest = f"{path}.bak.{datetime.datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(path, dest)
    for old in sorted(glob.glob(path + ".bak.*"))[:-keep]:
        try:
            os.unlink(old)
        except OSError:
            pass
    return dest


def saved_connection(home_path: str) -> Tuple[str, str]:
    """(base_url, api_key) from a previous run, else best-effort defaults."""
    url = key = ""
    inst = read_json(T3_SETTINGS_PATH).get("providerInstances", {}).get(INSTANCE_ID, {})
    for env in inst.get("environment", []):
        if env.get("name") == "ANTHROPIC_BASE_URL":
            url = env.get("value", "")
    key = read_json(os.path.join(os.path.expanduser(home_path), "settings.json")).get("env", {}).get("ANTHROPIC_AUTH_TOKEN", "")
    if not url:
        cli = read_json(OMNIROUTE_CLI_CONFIG)
        url = cli.get("contexts", {}).get(cli.get("currentContext", ""), {}).get("baseUrl", "")
    key = key or os.environ.get("OMNIROUTE_API_KEY", "")
    return os.environ.get("OMNIROUTE_BASE_URL", url), key


def write_claude_home(home_path: str, base_url: str, api_key: str) -> str:
    """Create the Claude config dir and point its settings.json at OmniRoute."""
    home = os.path.expanduser(home_path)
    os.makedirs(home, mode=0o700, exist_ok=True)  # holds the API key
    path = os.path.join(home, "settings.json")
    settings = read_json(path)
    env = settings.setdefault("env", {})
    env["ANTHROPIC_BASE_URL"] = base_url
    env["ANTHROPIC_AUTH_TOKEN"] = api_key
    # Claude Code enables discovery for any non-empty value (even "0"), so it must be unset
    env.pop("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", None)
    if os.path.exists(path):
        backup_file(path, keep=3)
    write_json_atomic(path, settings, mode=0o600)  # holds the API key
    return path


# Everything in ~/.claude is shared (symlinked) except per-folder state: the OmniRoute
# connection (settings.json, merged via share_settings), account files, and runtime caches.
LOCAL_ITEMS = {"settings.json", ".claude.json", ".credentials.json", ".last-cleanup", "backups", "cache",
               "sessions", "session-env", "shell-snapshots", "telemetry", "statsig"}
LOCAL_PREFIXES = ("settings.", ".claude.json", "policy-limits", "remote-settings")  # settings.* incl. private/build files
# settings.json keys that stay per-folder (connection/model are OmniRoute-specific)
LOCAL_SETTINGS_KEYS = {"env", "model", "apiKeyHelper"}


def is_local_item(name: str) -> bool:
    return name in LOCAL_ITEMS or name.startswith(LOCAL_PREFIXES) or ".bak" in name


def _merge_into(src_dir: str, dst_dir: str) -> None:
    """Move src_dir's entries into dst_dir (recursing into shared dirs; never overwriting),
    then remove src_dir if it ended up empty."""
    for name in os.listdir(src_dir):
        a, b = os.path.join(src_dir, name), os.path.join(dst_dir, name)
        if not os.path.lexists(b):
            os.rename(a, b)
        elif os.path.isdir(a) and not os.path.islink(a) and os.path.isdir(b) and not os.path.islink(b):
            _merge_into(a, b)
    if not os.listdir(src_dir):
        os.rmdir(src_dir)


def link_shared_assets(home_path: str, source_path: str = "~/.claude") -> List[str]:
    """Make every shareable item in the folder a symlink to ~/.claude.

    Items only in the folder are moved into ~/.claude first; a real folder in the way is
    merged into ~/.claude (conflicting leftovers go to `<name>.bak.<timestamp>`); a real
    file in the way is moved to `<name>.bak.<timestamp>`. Existing symlinks are left alone.
    """
    home = os.path.expanduser(home_path)
    source = os.path.expanduser(source_path)
    if os.path.abspath(home) == os.path.abspath(source) or not os.path.isdir(source):
        return []

    # Expose account-synced skills (e.g. ~/.claude/skills/synced/*/*) as top-level skills
    for smd in glob.glob(os.path.join(source, "skills", "synced", "*", "*", "SKILL.md")):
        sdir = os.path.dirname(smd)
        sname = os.path.basename(sdir)
        top = os.path.join(source, "skills", sname)
        if not os.path.lexists(top):
            try:
                os.symlink(sdir, top)
            except OSError:
                pass

    linked: List[str] = []
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    names = set(os.listdir(source)) | (set(os.listdir(home)) if os.path.isdir(home) else set())
    for item in sorted(n for n in names if not is_local_item(n)):
        src = os.path.join(source, item)
        dst = os.path.join(home, item)
        if os.path.islink(dst):
            continue
        try:
            if not os.path.lexists(src):
                os.rename(dst, src)  # only in the folder: move it into ~/.claude
            elif os.path.isdir(dst) and os.path.isdir(src):
                _merge_into(dst, src)
            if os.path.lexists(dst):
                os.rename(dst, f"{dst}.bak.{stamp}")
            os.symlink(src, dst)
            linked.append(item)
        except OSError:
            pass
    return linked


def share_settings(home_path: str, source_path: str = "~/.claude") -> List[str]:
    """Copy ~/.claude/settings.json keys (plugins, marketplaces, hooks, ...) into the
    folder's settings.json, keeping its own env/model. Returns the keys that changed."""
    home = os.path.expanduser(home_path)
    source = os.path.expanduser(source_path)
    if os.path.abspath(home) == os.path.abspath(source):
        return []
    src = read_json(os.path.join(source, "settings.json"))
    path = os.path.join(home, "settings.json")
    settings = read_json(path)
    changed = [k for k, v in src.items() if k not in LOCAL_SETTINGS_KEYS and settings.get(k) != v]
    if changed:
        settings.update({k: src[k] for k in changed})
        if os.path.exists(path):
            backup_file(path, keep=3)
        write_json_atomic(path, settings, mode=0o600)  # holds the API key
    return changed


def build_instance(existing: Dict[str, Any], base_url: str, home_path: str, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Update (or create) the T3 provider instance, preserving unrelated user settings."""
    wanted = {"ANTHROPIC_BASE_URL": base_url}
    # Claude Code enables discovery for any non-empty value (even "0"), so it must be unset
    env = [dict(e) for e in existing.get("environment", [])
           if e.get("name") != "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"]
    for name, value in wanted.items():
        for e in env:
            if e.get("name") == name:
                e["value"] = value
                break
        else:
            env.append({"name": name, "value": value, "sensitive": False})
    config = dict(existing.get("config", {}))
    config.update({"homePath": home_path, "customModels": entries})
    config.setdefault("autoCompactWindow", "300000")
    inst = dict(existing)
    inst.update({"driver": "claudeAgent", "displayName": existing.get("displayName", DISPLAY_NAME),
                 "environment": env, "enabled": True, "config": config})
    return inst


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_link(home_path: str) -> int:
    if not os.path.isdir(os.path.expanduser(home_path)):
        print(red(f"  {home_path} doesn't exist yet — run the setup first."))
        return 1
    linked, shared = link_shared_assets(home_path), share_settings(home_path)
    print(green("  ✓ ") + (f"Linked: {', '.join(linked)}" if linked else "Links already up to date"))
    print(green("  ✓ ") + (f"Settings shared: {', '.join(shared)}" if shared else "Settings already up to date"))
    print(dim("  Restart Claude/T3 sessions using this folder to pick up the changes."))
    return 0


def cmd_status() -> int:
    inst = read_json(T3_SETTINGS_PATH).get("providerInstances", {}).get(INSTANCE_ID)
    if not inst:
        print("Omniroute provider: not set up yet. Run: python3 sync.py")
        return 0
    env = {e.get("name"): e.get("value") for e in inst.get("environment", [])}
    cfg = inst.get("config", {})
    models = cfg.get("customModels", [])
    print(f"Omniroute provider: {'enabled' if inst.get('enabled') else 'DISABLED'}")
    print(f"  Address:  {env.get('ANTHROPIC_BASE_URL', '(not set)')}")
    print(f"  Folder:   {cfg.get('homePath', '(default)')}")
    print(f"  Models:   {len(models)}")
    for m in models:
        slug = m.get("slug") if isinstance(m, dict) else m
        name = m.get("name", slug) if isinstance(m, dict) else m
        print(f"    • {name}  [{slug}]")
    cfg = load_config()
    srv, rules, naming = cfg["server"], cfg["models"], cfg["naming"]
    print(f"Daemon config: {DAEMON_CONFIG}" + ("" if os.path.exists(DAEMON_CONFIG) else " (not created yet; defaults shown)"))
    print(f"  Server:    {srv['url'] or '(from T3 settings)'}  key: {'in config' if srv['key'] else 'from Claude folder / OMNIROUTE_API_KEY'}"
          f"  quota key: {'in config' if srv['quotaKey'] else 'same as key'}")
    print(f"  Providers: {', '.join(rules['providers']) or 'all'}")
    print(f"  Include:   {', '.join(rules['include']) or '-'}   Exclude: {', '.join(rules['exclude']) or '-'}   Pinned: {len(rules['pinned'])}")
    print(f"  Naming:    {naming['style']}, reasoning levels {'grouped' if naming['groupReasoning'] else 'separate'}")
    port = cfg["daemon"]["port"]
    print(f"Quota endpoint: http://127.0.0.1:{port}/quota, token in {DEFAULT_TOKEN_FILE}"
          + ("" if os.path.exists(DEFAULT_TOKEN_FILE) else " (created on first `daemon` start)"))
    print("  Edit the config with: python3 sync.py config")
    print("  Add it once in T3 Code: Settings → Providers → Usage providers → Add HTTP source (URL + bearer token).")
    return 0


def pick_connection(args: argparse.Namespace) -> Tuple[str, str, List[str]]:
    """Ask for address + key until OmniRoute accepts them. Returns (url, key, model_ids)."""
    saved_url, saved_key = saved_connection(args.home_path)
    url_default = args.url or saved_url or f"http://localhost:{DEFAULT_PORT}"
    key_default = args.key or saved_key
    interactive = not args.yes
    while True:
        try:
            if interactive:
                print(dim("  Example: 192.168.1.20:20128   or   http://localhost:20128"))
                typed = ask("OmniRoute address", url_default)
                url_default = typed  # remembered if we have to ask again
                url = normalize_url(typed)
                if key_default:
                    print(dim(f"  Press Enter to reuse the saved key ({mask(key_default)})."))
                else:
                    print(dim("  Your typing is hidden — paste the key and press Enter."))
                key = ask_secret("API key") or key_default
                if not key:
                    raise OmniRouteError("An API key is required.")
            else:
                url, key = normalize_url(url_default), key_default
                if not key:
                    raise OmniRouteError("--yes needs a key: pass --key or set OMNIROUTE_API_KEY.")
            print(f"  Connecting to {url} …")
            ids = fetch_models(url, key)
            print(green(f"  ✓ Connected — {len(ids)} models available."))
            return url, key, ids
        except OmniRouteError as e:
            print(red(f"  ✗ {e}"))
            if not interactive:
                raise
            if not confirm("Try again?", True):
                raise UserAbort()


def pick_models(ids: List[str], args: argparse.Namespace) -> List[str]:
    by_provider: Dict[str, List[str]] = {}
    for mid in ids:
        by_provider.setdefault(provider_of(mid), []).append(mid)

    is_claude = lambda m: "claude" in m.lower()
    patterns = split_list(args.models)
    wanted_providers = {p.strip() for p in args.providers.split(",")} if args.providers else None

    # --- providers ---
    if wanted_providers is not None:
        chosen_providers = {p for p in by_provider if p in wanted_providers}
    elif args.yes or len(by_provider) == 1:
        chosen_providers = {p for p, ms in by_provider.items() if any(is_claude(m) for m in ms)} or set(by_provider)
    else:
        step(3, 5, "Choose providers")
        items = [(p, provider_label(p), f"{len(ms)} model{'s' * (len(ms) != 1)}" + (f", {sum(map(is_claude, ms))} Claude" if any(map(is_claude, ms)) else ""))
                 for p, ms in sorted(by_provider.items())]
        pre = {p for p, ms in by_provider.items() if any(is_claude(m) for m in ms)}
        chosen_providers = checklist("Which providers do you want in T3 Code?",
                                     "Providers that serve Claude models are pre-selected.", items, pre)
    candidates = [m for m in ids if provider_of(m) in chosen_providers]
    if not candidates:
        raise OmniRouteError("No models selected.")

    # --- models ---
    if args.yes or args.models or args.all:
        picked = [m for m in candidates if args.all or (matches_any(m, patterns) if patterns else is_claude(m))]
        return picked
    step(4, 5, "Choose models")
    items: List[Item] = []
    for m in candidates:
        base, eff = split_effort(m)
        if base in ids and eff:
            continue  # folded into the base model's Reasoning dropdown
        variants = [split_effort(x)[1] for x in candidates if split_effort(x)[0] == m and split_effort(x)[1]]
        detail = ("Reasoning: " + "/".join(sorted(variants, key=EFFORT_ORDER.index))) if variants else ""
        items.append((m, f"{provider_label(provider_of(m))} · {pretty_name(m)}", detail))
    pre = {k for k, _, _ in items if is_claude(k)}
    keys = checklist("Which models do you want in T3 Code?",
                     "Claude models are pre-selected. Reasoning levels are folded into one model.", items, pre)
    picked = [m for m in candidates if (split_effort(m)[0] if split_effort(m)[0] in ids and split_effort(m)[1] else m) in keys]
    return picked


def pick_tag_style(sample_id: str) -> str:
    print(bold("\n  How should model names show their provider?"))
    for i, style in enumerate(TAG_STYLES, 1):
        print(f"    {i}) {tagged_name(sample_id, style)}")
    while True:
        reply = ask("Choose a number", "1")
        if reply.isdigit() and 1 <= int(reply) <= len(TAG_STYLES):
            return TAG_STYLES[int(reply) - 1]
        print(red("  Please type one of the numbers above."))


def cmd_setup(args: argparse.Namespace) -> int:
    print(bold("\n  OmniRoute → T3 Code setup"))
    print(dim("  This connects T3 Code to your OmniRoute so you can pick its models in the model menu.\n"))
    if not os.path.exists(T3_SETTINGS_PATH):
        print(red(f"  Couldn't find T3 Code's settings at {T3_SETTINGS_PATH}."))
        print("  Open T3 Code at least once, then run this again.")
        return 1

    cfg = load_config()
    step(1, 5, "Where is your OmniRoute?")
    url, key, ids = pick_connection(args)
    catalog = set(ids)

    if args.yes:
        step(2, 5, "Choosing models automatically")
    else:
        step(2, 5, "Where should the Claude config folder live?")
        args.home_path = ask("Folder", args.home_path)
    picked = pick_models(ids, args)
    if not picked:
        print(red("  No models selected — nothing to do."))
        return 1
    if args.source_tag is None:
        args.source_tag = "prefix" if args.yes else pick_tag_style(picked[0])
    entries = build_entries(picked, catalog, args.source_tag, group=not args.no_group)

    step(5, 5, "Review and apply")
    print(f"  Address : {url}")
    print(f"  API key : {mask(key)}")
    print(f"  Folder  : {args.home_path}" + (" (linked to ~/.claude except its OmniRoute connection)" if not args.no_link else ""))
    print(f"  Models  : {len(entries)} entries ({len(picked)} variants)")
    for e in entries[:12]:
        efforts = [o["id"] for d in e.get("capabilities", {}).get("optionDescriptors", []) for o in d.get("options", [])]
        print(f"    • {e['name']}" + (dim(f"  (Reasoning: {'/'.join(efforts)})") if efforts else ""))
    if len(entries) > 12:
        print(dim(f"    … and {len(entries) - 12} more"))

    if args.dry_run:
        print(yellow("\n  Dry run — nothing was written."))
        return 0
    if not args.yes and not confirm("\n  Apply these settings?", True):
        raise UserAbort()

    settings = read_json(T3_SETTINGS_PATH)
    instances = settings.setdefault("providerInstances", {})
    existing = instances.get(INSTANCE_ID, {})
    home_file = write_claude_home(args.home_path, url, key)
    linked = [] if args.no_link else link_shared_assets(args.home_path)
    shared = [] if args.no_link else share_settings(args.home_path)
    backup = backup_file(T3_SETTINGS_PATH)
    instances[INSTANCE_ID] = build_instance(existing, url, args.home_path, entries)
    write_json_atomic(T3_SETTINGS_PATH, settings)
    # Remember the rules for `daemon`. Rules from flags/defaults pick up new matching models;
    # a hand-picked list is pinned, so it stays exactly as chosen.
    hand_picked = not (args.yes or args.models or args.all)
    cfg["server"]["url"] = url
    cfg["homePath"] = args.home_path
    cfg["naming"] = {"style": args.source_tag, "groupReasoning": not args.no_group}
    cfg["models"] = ({"providers": [], "include": [], "exclude": [], "pinned": sorted(picked)} if hand_picked else
                     {"providers": split_list(args.providers), "exclude": [], "pinned": [],
                      "include": ["*"] if args.all else split_list(args.models) or ["*claude*"]})
    save_config(cfg)

    print(green("\n  ✓ All done!"))
    print(f"  • Claude folder ready : {os.path.expanduser(args.home_path)}")
    print(f"  • Credentials saved   : {home_file} (private, mode 600)")
    if linked:
        print(f"  • Shared assets linked: {', '.join(linked)} (from ~/.claude)")
    if shared:
        print(f"  • Settings shared     : {', '.join(shared)} (from ~/.claude/settings.json)")
    print(f"  • T3 provider         : '{DISPLAY_NAME}' with {len(entries)} models" + (" (updated)" if existing else " (created)"))
    print(f"  • Rules for `daemon`  : {DAEMON_CONFIG} (edit with: python3 sync.py config)")
    if backup:
        print(dim(f"  • Backup of old T3 settings: {backup}"))
    print(bold("\n  Next: open T3 Code's model menu and pick an Omniroute model.") + dim(" (Restart T3 Code if it doesn't show up.)"))
    print(dim("  Re-run this script any time to add/remove models — your address and key are remembered.\n"))
    return 0


# --------------------------------------------------------------------------- #
# Daemon: keep customModels fresh + serve OmniRoute quota to T3 Code
# --------------------------------------------------------------------------- #

log = logging.getLogger("t3-omniroute-sync")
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


def fetch_quota(base_url: str, api_key: str, timeout: float = 15.0) -> Dict[str, Any]:
    req = urllib.request.Request(base_url + "/api/usage/quota",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise OmniRouteError(f"OmniRoute refused /api/usage/quota (HTTP {e.code}): the key needs manage scope. "
                                 "Export a manage-scope key as OMNIROUTE_API_KEY and restart the daemon.")
        raise OmniRouteError(f"OmniRoute answered /api/usage/quota with HTTP {e.code}.")
    except (urllib.error.URLError, OSError) as e:
        raise OmniRouteError(f"Can't reach {base_url} for quota ({getattr(e, 'reason', e)}).")
    except ValueError:
        raise OmniRouteError("/api/usage/quota didn't return JSON.")
    if not isinstance(data, dict) or not isinstance(data.get("providers"), list):
        raise OmniRouteError("Unexpected response from /api/usage/quota.")
    return data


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


# --------------------------------------------------------------------------- #
# Config editor (TUI): `t3-omniroute-sync config`
# --------------------------------------------------------------------------- #

# (id, label, kind, section, key, hint)
CONFIG_FIELDS = [
    ("url", "Server address", "text", "server", "url", "empty = the one saved in T3"),
    ("key", "API key", "secret", "server", "key", "empty = key in the Claude folder"),
    ("quotaKey", "Quota key (manage scope)", "secret", "server", "quotaKey", "empty = same as API key"),
    ("providers", "Providers", "providers", "models", "providers", "⏎ to pick · none = all"),
    ("include", "Include", "list", "models", "include", "wildcards, comma-separated"),
    ("exclude", "Exclude", "list", "models", "exclude", "wildcards, comma-separated"),
    ("pinned", "Pinned models", "pinned", "models", "pinned", "⏎ to pick · always imported"),
    ("style", "Name style", "style", "naming", "style", "←/→ to change"),
    ("group", "Group reasoning levels", "bool", "naming", "groupReasoning", "←/→ to toggle"),
    ("intervalModels", "Model re-sync (seconds)", "number", "daemon", "intervalModels", ""),
    ("intervalQuota", "Quota refresh (seconds)", "number", "daemon", "intervalQuota", ""),
    ("port", "Quota endpoint port", "number", "daemon", "port", "daemon restart needed"),
]


def field_display(cfg: Dict[str, Any], field: tuple) -> str:
    _, _, kind, section, key, _ = field
    v = cfg[section][key]
    if kind in ("text", "secret"):
        return (mask(v) if kind == "secret" else v) if v else "(auto)"
    if kind in ("list", "providers"):
        return ", ".join(v) or ("all" if kind == "providers" else "-")
    if kind == "pinned":
        return f"{len(v)} model{'s' * (len(v) != 1)}"
    if kind == "bool":
        return "yes" if v else "no"
    return str(int(v)) if kind == "number" and float(v).is_integer() else str(v)


def field_raw(cfg: Dict[str, Any], field: tuple) -> str:
    """What the line editor starts with (keys start empty: they're never shown)."""
    _, _, kind, section, key, _ = field
    v = cfg[section][key]
    return "" if kind == "secret" else ", ".join(v) if isinstance(v, list) else field_display(cfg, field) if kind == "number" else str(v)


def set_field(cfg: Dict[str, Any], field: tuple, raw: str) -> None:
    """Parse typed text into the config. Raises ValueError with a message for the user."""
    fid, label, kind, section, key, _ = field
    raw = raw.strip()
    if kind == "text":
        try:
            value: Any = normalize_url(raw) if raw else ""
        except OmniRouteError as e:
            raise ValueError(str(e))
    elif kind == "secret":
        value = raw
    elif kind in ("list", "providers"):
        value = split_list(raw)
    elif kind == "number":
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{label}: type a number.")
        if value <= 0 or (fid == "port" and not (value.is_integer() and value < 65536)):
            raise ValueError(f"{label}: out of range.")
        value = int(value) if value.is_integer() else value
    else:
        raise ValueError(f"{label} isn't edited by typing.")
    cfg[section][key] = value


def preview_entries(cfg: Dict[str, Any], catalog: List[str]) -> List[Dict[str, Any]]:
    """The customModels entries these rules would produce from this catalog."""
    picked = select_models(catalog, cfg["models"])
    return build_entries(picked, set(catalog), cfg["naming"]["style"], group=cfg["naming"]["groupReasoning"])


def resolved_server(cfg: Dict[str, Any]) -> Dict[str, Any]:
    c = copy.deepcopy(cfg)
    resolve_server(c)
    return c


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config()  # a broken file stops here with the reason; fix it by hand
    if not (curses and sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"Needs an interactive terminal. Edit {DAEMON_CONFIG} by hand instead (see README → Daemon).")
        return 1
    saved = curses.wrapper(_config_app, cfg)
    print(green(f"  ✓ Saved {DAEMON_CONFIG}") if saved else dim("  No changes saved."))
    return 0


def _config_app(stdscr, cfg: Dict[str, Any]) -> bool:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    colors = {}
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        for i, (name, fg) in enumerate([("cyan", curses.COLOR_CYAN), ("green", curses.COLOR_GREEN),
                                        ("red", curses.COLOR_RED), ("yellow", curses.COLOR_YELLOW)], 1):
            curses.init_pair(i, fg, bg)
            colors[name] = curses.color_pair(i)
    col = lambda name: colors.get(name, 0)
    state = {"cursor": 0, "catalog": None, "status": ("", 0), "saved": copy.deepcopy(cfg), "wrote": False}

    def put(y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = stdscr.getmaxyx()
        if 0 <= y < h and x < w - 1:
            try:
                stdscr.addnstr(y, x, text, w - 1 - x, attr)
            except curses.error:
                pass

    def say(text: str, kind: str = "") -> None:
        state["status"] = (text, col(kind))

    def connect() -> None:
        say("Connecting…")
        draw()
        srv = resolved_server(cfg)["server"]
        try:
            state["catalog"] = fetch_models(srv["url"], srv["key"], timeout=8)
        except OmniRouteError as e:
            state["catalog"] = None
            return say(f"✗ {e}", "red")
        msg = f"✓ {srv['url']}: {len(state['catalog'])} models"
        try:
            n = len(map_quota(fetch_quota(srv["url"], srv["quotaKey"], timeout=8))["accounts"])
            msg += f" · quota OK ({n} account{'s' * (n != 1)})"
        except OmniRouteError as e:
            msg += f" · quota: {e}"
        say(msg, "green")

    def prompt(label: str, initial: str, secret: bool) -> Optional[str]:
        h, _ = stdscr.getmaxyx()
        text = initial
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        while True:
            stdscr.move(h - 1, 0)
            stdscr.clrtoeol()
            shown = "•" * len(text) if secret else text
            put(h - 1, 0, f" {label}: ", curses.A_BOLD)
            put(h - 1, len(label) + 3, shown)
            stdscr.move(h - 1, min(len(label) + 3 + len(shown), stdscr.getmaxyx()[1] - 2))
            ch = stdscr.get_wch()
            if ch in ("\n", "\r", curses.KEY_ENTER):
                break
            if ch == "\x1b":
                text = None
                break
            if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                text = text[:-1]
            elif ch == "\x15":  # Ctrl-U
                text = ""
            elif isinstance(ch, str) and ch.isprintable():
                text += ch
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        return text

    def pick(field: tuple) -> None:
        _, label, kind, section, key, _ = field
        if state["catalog"] is None:
            connect()
        catalog = state["catalog"]
        if catalog is None:
            if kind == "providers":  # still editable by typing
                raw = prompt(f"{label} (comma-separated)", field_raw(cfg, field), False)
                if raw is not None:
                    set_field(cfg, field, raw)
            return
        if kind == "providers":
            counts: Dict[str, int] = {}
            for m in catalog:
                counts[provider_of(m)] = counts.get(provider_of(m), 0) + 1
            items = [(p, provider_label(p), f"{n} model{'s' * (n != 1)}  [{p}]") for p, n in sorted(counts.items())]
            title, sub = "Providers to import from", "None ticked = all providers."
        else:
            by_rules = set(select_models(catalog, dict(cfg["models"], pinned=[])))
            items = [(m, f"{provider_label(provider_of(m))} · {pretty_name(m)}",
                      "also matched by your rules" if m in by_rules else m) for m in catalog]
            title, sub = "Pinned models (always imported)", "Use this for one-off models; rules cover the rest."
        try:
            cfg[section][key] = sorted(_curses_checklist(stdscr, title, sub, items, set(cfg[section][key])))
        except UserAbort:
            pass
        try:
            curses.curs_set(0)
        except curses.error:
            pass

    def draw() -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        put(0, 1, "OmniRoute → T3 Code", curses.A_BOLD | col("cyan"))
        put(0, 21, "· daemon config", curses.A_BOLD)
        path = DAEMON_CONFIG.replace(os.path.expanduser("~"), "~", 1)
        put(0, max(38, w - len(path) - 2), path, curses.A_DIM)
        text, attr = state["status"]
        put(1, 1, text, attr)
        for i, field in enumerate(CONFIG_FIELDS):
            y = 3 + i
            sel = i == state["cursor"]
            put(y, 1, ("❯ " if sel else "  ") + field[1].ljust(26), curses.A_BOLD if sel else 0)
            value = field_display(cfg, field)
            put(y, 30, value, (curses.A_REVERSE if sel else 0) | col("cyan"))
            put(y, 32 + len(value), field[5], curses.A_DIM)
        y = 4 + len(CONFIG_FIELDS)
        if state["catalog"] is None:
            put(y, 1, "Preview: press t to connect and see which models the rules import.", curses.A_DIM)
        else:
            entries = preview_entries(cfg, state["catalog"])
            put(y, 1, f"Preview: {len(entries)} model{'s' * (len(entries) != 1)} in T3", curses.A_BOLD | col("green"))
            names = [e["name"] + (" (" + "/".join(o["id"] for d in e.get("capabilities", {}).get("optionDescriptors", [])
                                                  for o in d["options"]) + ")" if e.get("capabilities") else "") for e in entries]
            colw = max([len(n) for n in names] + [20]) + 3
            ncols, rows = max(1, (w - 2) // colw), max(0, h - y - 3)
            for k, name in enumerate(names[: ncols * rows]):
                put(y + 1 + k % rows if rows else y, 1 + (k // rows) * colw if rows else 1, name)
            if len(names) > ncols * rows:
                put(h - 2, 1, f"… and {len(names) - ncols * rows} more", curses.A_DIM)
        dirty = cfg != state["saved"]
        put(h - 1, 1, "↑↓ move  ⏎ edit  ←→ change  t test  s save  y save+sync  q quit", curses.A_DIM)
        if dirty:
            put(h - 1, w - 11, "● unsaved", col("yellow"))
        stdscr.refresh()

    def save(sync_now: bool) -> None:
        save_config(cfg)
        state["saved"], state["wrote"] = copy.deepcopy(cfg), True
        if not sync_now:
            return say("✓ Saved. A running daemon picks it up on its next cycle.", "green")
        say("Saved. Syncing…")
        draw()
        try:
            changes = sync_models(resolved_server(cfg))
            say(f"✓ Saved and synced: {len(changes)} change(s) in T3" if changes else "✓ Saved; T3 already up to date.", "green")
        except OmniRouteError as e:
            say(f"Saved, but sync failed: {e}", "red")

    connect()
    while True:
        draw()
        key = stdscr.getch()
        field = CONFIG_FIELDS[state["cursor"]]
        kind = field[2]
        if key in (curses.KEY_UP, ord("k")):
            state["cursor"] = (state["cursor"] - 1) % len(CONFIG_FIELDS)
        elif key in (curses.KEY_DOWN, ord("j"), 9):
            state["cursor"] = (state["cursor"] + 1) % len(CONFIG_FIELDS)
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT, 10, 13, curses.KEY_ENTER, ord(" ")) and kind in ("style", "bool"):
            if kind == "bool":
                cfg["naming"]["groupReasoning"] = not cfg["naming"]["groupReasoning"]
            else:
                step_ = -1 if key == curses.KEY_LEFT else 1
                cfg["naming"]["style"] = TAG_STYLES[(TAG_STYLES.index(cfg["naming"]["style"]) + step_) % len(TAG_STYLES)]
        elif key in (10, 13, curses.KEY_ENTER):
            if kind in ("providers", "pinned"):
                pick(field)
            else:
                raw = prompt(field[1], field_raw(cfg, field), kind == "secret")
                if raw is not None:
                    try:
                        set_field(cfg, field, raw)
                        say("")
                        if kind in ("text", "secret") and field[0] != "quotaKey":
                            state["catalog"] = None  # new server/key: reconnect for the preview
                    except ValueError as e:
                        say(f"✗ {e}", "red")
        elif key == ord("t"):
            connect()
        elif key == ord("s"):
            save(False)
        elif key == ord("y"):
            save(True)
        elif key in (ord("q"), 27):
            if cfg == state["saved"]:
                return state["wrote"]
            say("Unsaved changes: s save & quit · d discard · any other key to stay", "yellow")
            draw()
            answer = stdscr.getch()
            if answer == ord("s"):
                save(False)
                return True
            if answer == ord("d"):
                return state["wrote"]
            say("")


SERVICE_LABEL = "com.github.anisabdellatif.t3-omniroute-sync"


def cmd_install_service(args: argparse.Namespace) -> int:
    """Write a launchd agent (macOS) or systemd user unit (Linux). Does not load it."""
    argv = [sys.executable, os.path.abspath(__file__), "daemon"]  # everything else comes from the config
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
        start = f"launchctl bootstrap gui/$(id -u) {path}"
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


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Set up OmniRoute as a provider in T3 Code. Run with no options for the guided wizard. "
                    f"The daemon reads its rules from {DAEMON_CONFIG}; flags given to it apply to that run only.",
        epilog="Commands: 'config' edits the daemon's config in a full-screen editor; 'daemon' keeps the model list fresh and serves OmniRoute quota to T3 Code; "
               "'install-service' writes a launchd/systemd unit for it (not started).")
    p.add_argument("command", nargs="?", choices=["config", "daemon", "install-service"], help="Run without a command for the wizard")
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
    d.add_argument("--once", action="store_true", help="daemon: sync models once, print the quota JSON, exit")
    args = p.parse_args(argv)
    if os.environ.get("OMNIROUTE_API_KEY") and not args.key:
        args.key = os.environ["OMNIROUTE_API_KEY"]

    os.environ.setdefault("ESCDELAY", "25")
    try:
        if args.command == "config":
            return cmd_config(args)
        if args.command == "daemon":
            return cmd_daemon(args)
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


if __name__ == "__main__":
    sys.exit(main())
