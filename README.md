# t3-omniroute-sync

Use your **[OmniRoute](https://github.com/diegosouzapw/OmniRoute)** models inside **T3 Code**, set up by a short guided wizard.

- **Zero dependencies.** Python 3.8+ standard library only.
- **Live catalog.** Models come from your server's `/v1/models`, so you only see models that work.
- **Safe.** Your T3 settings are backed up first, written atomically, and left untouched if you cancel.
- **Re-runnable.** Run it again any time to add or remove models. Your address and key are remembered.

## Quick start

```bash
git clone https://github.com/AnisAbdellatif/t3-omniroute-sync.git
cd t3-omniroute-sync
python3 sync.py
```

Open T3 Code at least once beforehand so its settings file exists. After the wizard finishes, pick an **Omniroute** model in T3 Code's model menu. Restart T3 Code if it doesn't appear.

You can also install it as a command:

```bash
uv tool install .      # or: pipx install .
t3-omniroute-sync
```

## What the wizard asks

| Step | Question |
|---|---|
| 1 | **OmniRoute address**, e.g. `192.168.1.20`, `localhost:20128` or `http://host:20128`. The default port is added for you. |
| 1 | **API key**. Typing is hidden, and a saved key can be reused with Enter. |
| 2 | **Claude config folder**, default `~/claude_omniroute`. |
| 3 | **Providers**, with Claude-serving providers pre-selected. |
| 4 | **Models**, with Claude models pre-selected. |
| – | **Name style**: how the provider appears in model names (see below). |
| 5 | **Review and apply**. |

Checklist keys: `↑`/`↓` move, `space` ticks, `a` all, `n` none, `/` search, `enter` done, `q` cancel. Terminals without curses get a numbered fallback.

### What gets written

| File | Change |
|---|---|
| `~/.t3/userdata/settings.json` | Adds or updates an `omniroute` provider instance (backup: `settings.json.bak.<time>`, last 10 kept). Other settings are preserved. |
| `<folder>/settings.json` | Holds `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN`. The file is mode `600` and the folder mode `700`. |
| `<folder>/*` | Everything in `~/.claude` (skills, commands, agents, plugins, hooks, projects/memory, history, `CLAUDE.md`, ...) is symlinked in, so `~/.claude` is the single place to set things up. Items only in the folder are moved into `~/.claude`; a real folder in the way is merged into it (conflicting leftovers go to `<name>.bak.<timestamp>`). Not linked: `settings.json` and other `settings.*` files (e.g. a `settings.private.json` with secrets), `.claude.json`, `.credentials.json`, `policy-limits*`, `remote-settings*`, and runtime caches (`sessions`, `session-env`, `shell-snapshots`, `cache`, `telemetry`, `backups`, `statsig`). |
| `<folder>/settings.json` (shared keys) | Holds the OmniRoute connection. Every other `~/.claude/settings.json` key (all but `env`, `model`, `apiKeyHelper`, e.g. `enabledPlugins`, `extraKnownMarketplaces`, `hooks`, `statusLine`) is copied in on each run. |

## Name styles

Choose how the provider is shown in the model menu:

| Style | Example |
|---|---|
| `prefix` (default) | `[Antigravity] Claude Sonnet 5.5` |
| `short-prefix` | `[AG] Claude Sonnet 5.5` |
| `suffix` | `Claude Sonnet 5.5 (Antigravity)` |
| `short-suffix` | `Claude Sonnet 5.5 (AG)` |
| `none` | `Claude Sonnet 5.5` |

Short codes: `AG` Antigravity, `A` Anthropic, `OAI` OpenAI, `G` Gemini, `GH` GitHub, `CX` Codex, `OR` OpenRouter, `DS` DeepSeek. Unknown providers use their initials.

## Reasoning levels

OmniRoute lists reasoning variants as separate models (`-low`, `-medium`, `-high`, `-xhigh`, `-max`). The wizard folds them into **one model with a *Reasoning* dropdown**, but only when the plain model really exists on your server. Otherwise each level stays its own entry. This avoids T3 sending a name OmniRoute doesn't serve (`Model '…' is not available in the active live catalog`). Use `--no-group` to keep every level separate.

## Command-line options

| Option | Meaning |
|---|---|
| `--status` | Show the current Omniroute setup in T3 and exit |
| `daemon` | Keep models fresh and serve quota to T3 (see [Daemon](#daemon)) |
| `install-service` | Write a launchd/systemd unit for the daemon (not started) |
| `--dry-run` | Show what would change, write nothing |
| `-y`, `--yes` | No questions; use flags and defaults |
| `--url`, `--key` | Address and key. The key can also come from `OMNIROUTE_API_KEY`. |
| `--providers a,b` | Only these provider ids, e.g. `antigravity,claude` |
| `--models REGEX` | Only model ids matching this regex (default: Claude models) |
| `--all` | Every model of the chosen providers |
| `--home-path DIR` | Claude config folder (default `~/claude_omniroute`) |
| `--no-link` | Don't link the folder to `~/.claude` or share its settings |
| `--link-only` | Only (re)link the folder to `~/.claude` and share settings, then exit (no OmniRoute/T3 changes). Run after changing `~/.claude/settings.json` |
| `--source-tag STYLE` | `prefix`, `short-prefix`, `suffix`, `short-suffix` or `none` |
| `--no-group` | Don't fold reasoning levels into one model |
| `--version` | Print the version |

Non-interactive example:

```bash
OMNIROUTE_API_KEY=sk-… python3 sync.py -y --url 192.168.1.20 \
  --providers antigravity --source-tag short-prefix
```

## Daemon
`daemon` runs in the background and does two things:

1. **Keeps the model list fresh.** Every `--interval-models` seconds (default 600) it re-reads `/v1/models` and rewrites `customModels` in T3's settings **only if the result differs** (backup only when it writes). If OmniRoute is unreachable or errors, the current list is kept: it never writes an empty or partial list. T3 picks up the change without a restart (it watches `settings.json`).
2. **Shows OmniRoute quota in T3 Code** (Usage → Limits, thread details). It serves `GET http://127.0.0.1:20130/quota` in T3's HTTP quota source format, from a cache refreshed every `--interval-quota` seconds (default 60) from OmniRoute's `/api/usage/quota`. One account per OmniRoute connection; connections with unknown quota are left out. Data older than 10 minutes gets HTTP 503.

**Selection.** The wizard saves your selection to `~/.config/t3-omniroute-sync/daemon.json` (mode `600`). A selection made by rule (`-y`, `--models`, `--all`) **adds new matching models automatically**. A hand-picked list from the checklist stays fixed; re-run the wizard to change it. Selection flags passed to `daemon` (`--providers`, `--models`, `--all`, `--source-tag`, `--no-group`) override and update the saved selection.

**Key.** `/api/usage/*` needs an OmniRoute key with **manage** scope (a plain chat key gets 401/403; the daemon then logs why and keeps syncing models). A key passed with `--key` or `OMNIROUTE_API_KEY` is saved in `daemon.json` so a service can use it. It is never written to T3's settings, logs or responses.

```sh
OMNIROUTE_API_KEY=<manage-scope key> python3 sync.py daemon --once --dry-run   # what would change + the quota JSON
OMNIROUTE_API_KEY=<manage-scope key> python3 sync.py daemon                     # run in the foreground
```
On first start it creates a random bearer token in `~/.config/t3-omniroute-sync/quota-token` (mode `600`) and prints the URL and token. Add them **once** in T3 Code: *Settings → Providers → Usage providers → Add HTTP source*. The daemon can't do this for you.

**Run as a service.** `install-service` writes the unit but doesn't start it:

```sh
python3 sync.py install-service      # macOS: ~/Library/LaunchAgents/…plist (RunAtLoad, KeepAlive, log in ~/Library/Logs)
                                     # Linux: ~/.config/systemd/user/t3-omniroute-sync.service
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.github.anisabdellatif.t3-omniroute-sync.plist
systemctl --user daemon-reload && systemctl --user enable --now t3-omniroute-sync   # Linux
```

| Option | Meaning |
| --- | --- |
| `--interval-models S` | Seconds between model re-syncs (default 600) |
| `--interval-quota S` | Seconds between quota refreshes (default 60) |
| `--port N`, `--bind ADDR` | Quota endpoint (default `127.0.0.1:20130`) |
| `--token-file PATH` | Bearer token file (default `~/.config/t3-omniroute-sync/quota-token`) |
| `--once` | Sync models once, print the quota JSON, exit (add `--dry-run` to write nothing) |

Quota windows are labelled *Quota* with kind `other`: OmniRoute's `/api/usage/quota` reports a per-connection rate-limit signal, not session/weekly windows.

## Troubleshooting

- **"Couldn't find T3 Code's settings"**: open T3 Code once, then re-run.
- **"OmniRoute rejected the API key"**: create or copy a key in the OmniRoute dashboard under *API Keys*.
- **Models don't show up**: restart T3 Code.
- **Quota source shows "Could not read the HTTP quota source"**: check `daemon` is running and its log. A 401/403 from OmniRoute means the key lacks manage scope.
- **Undo**: restore the newest `~/.t3/userdata/settings.json.bak.*` file.

## Development

```bash
python3 -m unittest discover -s tests
```

## License

[MIT](LICENSE) © Anis Abdellatif
