"""`config`: full-screen editor for the daemon's config file."""
from __future__ import annotations

import argparse
import copy
import os
import sys
from typing import Any, Dict, List, Optional

from .common import DAEMON_CONFIG, OmniRouteError, TAG_STYLES, UserAbort
from .ui import _curses_checklist, curses, dim, green, mask
from .omniroute import fetch_models, fetch_quota, normalize_url
from .naming import build_entries, pretty_name, provider_label, provider_of
from .config import load_config, resolve_server, save_config, select_models, split_list
from .quota import map_quota, quota_lines
from .daemon import sync_models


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

    def usage_page() -> None:
        """Live quota, as T3 will show it. ↑↓ scroll, r refresh, any other key back."""
        top, lines = 0, None
        while True:
            if lines is None:
                say("Fetching quota…")
                draw()
                srv = resolved_server(cfg)["server"]
                try:
                    lines = quota_lines(map_quota(fetch_quota(srv["url"], srv["quotaKey"], timeout=8)))
                    say("")
                except OmniRouteError as e:
                    return say(f"✗ {e}", "red")
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            put(0, 1, "OmniRoute quota", curses.A_BOLD | col("cyan"))
            put(0, 18, "· what T3's Limits tab shows", curses.A_DIM)
            attrs = {"title": curses.A_BOLD, "ok": col("green"), "warn": col("yellow"), "high": col("red") | curses.A_BOLD}
            body = max(1, h - 3)
            top = max(0, min(top, len(lines) - body))
            for i, (text, level) in enumerate(lines[top: top + body]):
                put(2 + i, 1, text, attrs[level])
            put(h - 1, 1, "↑↓ scroll  r refresh  any other key: back", curses.A_DIM)
            stdscr.refresh()
            key = stdscr.getch()
            if key in (curses.KEY_UP, ord("k")):
                top -= 1
            elif key in (curses.KEY_DOWN, ord("j")):
                top += 1
            elif key == ord("r"):
                lines = None
            elif key != curses.KEY_RESIZE:
                return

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
        put(h - 1, 1, "↑↓ move  ⏎ edit  ←→ change  t test  u usage  s save  y save+sync  q quit", curses.A_DIM)
        if dirty:
            put(h - 1, w - 11, "● unsaved", col("yellow"))
        stdscr.refresh()

    def save(sync_now: bool) -> None:
        save_config(cfg)
        state["saved"], state["wrote"] = copy.deepcopy(cfg), True
        if not sync_now:
            return say("✓ Saved. A running daemon applies it within seconds.", "green")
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
        elif key == ord("u"):
            usage_page()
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
