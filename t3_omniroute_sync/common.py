"""Paths, constants and shared exceptions."""
from __future__ import annotations

import logging
import os


T3_SETTINGS_PATH = os.path.expanduser("~/.t3/userdata/settings.json")
OMNIROUTE_CLI_CONFIG = os.path.expanduser("~/.omniroute/config.json")
DEFAULT_HOME_PATH = "~/claude_omniroute"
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
    "antigravity": "Antigravity", "agy": "Antigravity", "claude": "Anthropic", "openai": "OpenAI", "gemini": "Gemini",
    "github": "GitHub", "codex": "Codex", "openrouter": "OpenRouter", "deepseek": "DeepSeek",
}
PROVIDER_SHORT = {
    "antigravity": "AG", "agy": "AG", "claude": "A", "openai": "OAI", "gemini": "G",
    "github": "GH", "codex": "CX", "openrouter": "OR", "deepseek": "DS",
}
TAG_STYLES = ["prefix", "short-prefix", "suffix", "short-suffix", "none"]


class UserAbort(Exception):
    pass


class OmniRouteError(Exception):
    pass


log = logging.getLogger("t3-omniroute-sync")
