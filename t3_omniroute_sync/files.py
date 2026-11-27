"""Reading/writing T3 settings and the Claude config folder (~/claude_omniroute)."""
from __future__ import annotations

import datetime
import glob
import json
import os
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from .common import DISPLAY_NAME, INSTANCE_ID, OMNIROUTE_CLI_CONFIG, OmniRouteError, T3_SETTINGS_PATH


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


def strip_generated_models(text: str) -> str:
    """git clean filter for a T3 settings.json kept in a repo: blank the Omniroute customModels the
    daemon regenerates, so syncs don't show up as diffs. Anything unparseable passes through."""
    try:
        data = json.loads(text)
        models = data["providerInstances"][INSTANCE_ID]["config"]
    except (ValueError, KeyError, TypeError):
        return text
    if not isinstance(models, dict) or not models.get("customModels"):
        return text
    models["customModels"] = []
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"  # T3's own format
