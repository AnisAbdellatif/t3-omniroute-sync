"""Terminal helpers: colors, prompts and the checklist widget (curses with a plain-text fallback)."""
from __future__ import annotations

import getpass
import os
import re
import sys
from typing import List, Tuple

try:  # curses is missing on some Windows Pythons; we fall back to plain prompts
    import curses
except ImportError:  # pragma: no cover
    curses = None  # type: ignore

from .common import UserAbort


_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(t: str) -> str: return _c("1", t)
def dim(t: str) -> str: return _c("2", t)
def green(t: str) -> str: return _c("32", t)
def red(t: str) -> str: return _c("31", t)
def cyan(t: str) -> str: return _c("36", t)
def yellow(t: str) -> str: return _c("33", t)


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
