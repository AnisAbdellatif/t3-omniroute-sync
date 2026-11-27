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
uv tool install git+https://github.com/AnisAbdellatif/t3-omniroute-sync.git   # or, from a clone: uv tool install .
t3-omniroute-sync
```

Update later with `uv tool upgrade t3-omniroute-sync` (from a clone: `git pull && uv tool install --reinstall .`). If you'll change the code, `uv tool install --editable .` makes the command run straight from the clone. After an update, restart the daemon service if you run one.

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
| `config` | Edit the daemon's config in a full-screen editor (see [Daemon](#daemon)) |
| `daemon` | Keep models fresh and serve quota to T3 (see [Daemon](#daemon)) |
| `install-service` | Run the daemon at login (launchd / systemd / Task Scheduler); add `--start` to start it now |
| `doctor` | Check the whole setup and say how to fix what's broken |
| `git-filter` | Git clean filter: empties the generated Omniroute `customModels` in a versioned copy of T3's settings (see [Versioning T3's settings](#versioning-t3s-settings)) |
| `--dry-run` | Show what would change, write nothing |
| `-y`, `--yes` | No questions; use flags and defaults |
| `--url`, `--key` | Address and key. The key can also come from `OMNIROUTE_API_KEY`. |
| `--providers a,b` | Only these provider ids, e.g. `antigravity,claude` |
| `--models 'a/claude-*,*-pro'` | Only model ids matching these wildcards (default: `*claude*`) |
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

1. **Keeps the model list fresh.** Every `daemon.intervalModels` seconds (default 600) it re-reads `/v1/models` and rewrites `customModels` in T3's settings **only if the result differs** (backup only when it writes). If OmniRoute is unreachable or errors, the current list is kept: it never writes an empty or partial list. T3 picks up the change without a restart (it watches `settings.json`).
2. **Shows OmniRoute quota in T3 Code** (Usage → Limits, thread details). It serves `GET http://127.0.0.1:20130/quota` in T3's HTTP quota source format, from a cache refreshed every `daemon.intervalQuota` seconds (default 60) from OmniRoute's `/api/usage/quota` (connections) and `/api/usage/provider-limits` (their windows). One account per OmniRoute connection, with its real windows: session/weekly for Claude and Codex, one session/weekly pair per model group for Antigravity ("Claude & GPT Models", "Gemini Models"), request/token limits for API-key connections. Unlimited or unknown windows are left out, as are cached limits of deleted connections. Data older than 10 minutes gets HTTP 503.

**Config file.** The daemon reads `~/.config/t3-omniroute-sync/daemon.json` (mode `600`) at every cycle and **within seconds of any edit** (it watches the file), so no restart is needed. It never writes the file: the wizard creates it, and flags given to `daemon` apply to that run only. If the file is broken (say, half-saved), the daemon logs why and keeps the last good config. Port and bind address need a restart.

```json
{
  "server":   {"url": "http://192.168.1.20:20128", "key": "", "quotaKey": ""},
  "homePath": "~/claude_omniroute",
  "models":   {"providers": ["antigravity"], "include": ["*claude*"], "exclude": ["*-preview*"], "pinned": []},
  "naming":   {"style": "prefix", "groupReasoning": true},
  "daemon":   {"intervalModels": 600, "intervalQuota": 60, "port": 20130, "bind": "127.0.0.1"}
}
```
| Key | Meaning |
| --- | --- |
| `server.url` | OmniRoute address. Empty: the one saved in T3's settings. |
| `server.key` | OmniRoute key. Empty: the key in the Claude folder, or `OMNIROUTE_API_KEY`. |
| `server.quotaKey` | Key for quota (needs **manage** scope). Empty: same as `key`. |
| `models.providers` | Only these provider ids. Empty: all. |
| `models.include` / `exclude` | Wildcards over the full model id (`*` = anything, `?` = one character), case-insensitive: `antigravity/claude-*`, `*-preview*`. New models that match are **added automatically**. |
| `models.pinned` | Exact model ids, always included. Models you tick by hand in the wizard go here, so they stay fixed. |
| `naming.style` | `prefix`, `short-prefix`, `suffix`, `short-suffix` or `none` |
| `naming.groupReasoning` | Fold reasoning levels into one model |
| `daemon.*` | Re-sync and quota intervals (seconds), quota endpoint port and address |

**Editing it.** Run `python3 sync.py config` (or `t3-omniroute-sync config`) for a full-screen editor:

```
 OmniRoute → T3 Code · daemon config            ~/.config/t3-omniroute-sync/daemon.json
 ✓ http://192.168.1.20:20128: 214 models · quota OK (3 accounts)

 ❯ Server address             (auto)  empty = the one saved in T3
   Include                    antigravity/*, claude/*  wildcards, comma-separated
   Exclude                    *gemini*  wildcards, comma-separated
   Name style                 short-prefix  ←/→ to change
   …
 Preview: 3 models in T3
 [AG] Claude Opus 5.5
 [AG] Claude Sonnet 5.5 (low/high)
 [A] Claude Haiku 5.5
 ↑↓ move  ⏎ edit  ←→ change  t test  s save  y save+sync  q quit
```
The preview shows what your rules import from the live catalog as you edit. Providers and pinned models open a checklist. `t` tests the server and quota key, `s` saves (a running daemon picks it up on its next cycle), `y` saves and syncs T3 right away. Keys are never shown, only masked. You can also edit the JSON by hand.

**Keys.** `/api/usage/*` needs an OmniRoute key with **manage** scope (a plain chat key gets 401/403; the daemon then logs why and keeps syncing models). Put it in `server.quotaKey`. Keys are never written to T3's settings, logs or responses.

```sh
python3 sync.py daemon --once --dry-run   # what would change + the quota JSON
python3 sync.py daemon                    # run in the foreground
```
On first start it creates a random bearer token in `~/.config/t3-omniroute-sync/quota-token` (mode `600`) and prints the URL and token. Add them **once** in T3 Code: *Settings → Providers → Usage providers → Add HTTP source*. The daemon can't do this for you.

**Bar cards for Claude and Codex.** T3 draws plain text rows for HTTP sources but its native bar cards (with icons) for CLIProxy hubs. The daemon also emulates the few CLIProxy management calls T3 makes, so add the same token a second time as *Add CLIProxy source* with URL `http://127.0.0.1:20130/` (no `/quota`). Claude and Codex accounts then show as bars; once T3 polls it, the HTTP list leaves those two out and keeps the rest (Antigravity, API-key providers), which T3 has no driver for.

**Run as a service.** `install-service --start` writes the service for your OS and (re)starts it; without `--start` it only writes it and prints the start command:

```sh
t3-omniroute-sync install-service --start
```
- macOS: launchd agent `~/Library/LaunchAgents/com.github.anisabdellatif.t3-omniroute-sync.plist` (RunAtLoad, KeepAlive, log in `~/Library/Logs/t3-omniroute-sync.log`)
- Linux: systemd user unit `~/.config/systemd/user/t3-omniroute-sync.service` (logs: `journalctl --user -u t3-omniroute-sync`). Without systemd (containers, WSL1) it writes nothing and suggests a crontab `@reboot` line instead.
- Windows: a Task Scheduler task `t3-omniroute-sync` at logon, run with `pythonw` (no console window); log in `%LOCALAPPDATA%\t3-omniroute-sync\daemon.log`

The service runs plain `daemon`; everything else comes from the config file.

Flags for `daemon` (this run only; they override the config):

| Option | Meaning |
| --- | --- |
| `--interval-models S`, `--interval-quota S` | Intervals |
| `--port N`, `--bind ADDR` | Quota endpoint |
| `--url`, `--key`, `--providers`, `--models`, `--all`, `--source-tag`, `--no-group` | Server and rules |
| `--token-file PATH` | Bearer token file (default `~/.config/t3-omniroute-sync/quota-token`) |
| `--log-file PATH` | Log there instead of stderr |
| `--once` | Sync models once, print the quota JSON, exit (add `--dry-run` to write nothing) |

Older OmniRoute versions without `/api/usage/provider-limits` get one *Quota* window per connection (kind `other`).

## Troubleshooting
Run `t3-omniroute-sync doctor` first: it checks every link (T3 settings, config, OmniRoute, your rules, quota, service, endpoint) and says how to fix what's broken. `--status` shows the setup plus service state, endpoint URL and the token command; in the `config` editor, `u` shows live usage bars.


- **"Couldn't find T3 Code's settings"**: open T3 Code once, then re-run.
- **"OmniRoute rejected the API key"**: create or copy a key in the OmniRoute dashboard under *API Keys*.
- **Models don't show up**: restart T3 Code.
- **Quota source shows "Could not read the HTTP quota source"**: check `daemon` is running and its log. A 401/403 from OmniRoute means the key lacks manage scope.
- **Undo**: restore the newest `~/.t3/userdata/settings.json.bak.*` file.

## Versioning T3's settings
If you keep `~/.t3/userdata/settings.json` in git, the generated model list makes noisy diffs. Have git store it empty by opting the file in:

```sh
echo 't3/settings.json filter=t3models' >> .gitattributes
git add --renormalize t3/settings.json
```
Every run of the tool (wizard, `--link-only`, `daemon`, ...) defines the `t3models` filter in your global git config (`filter.t3models.clean`) if it's missing or points at a command that no longer exists, so every clone on the machine works with no setup. It only affects repos whose `.gitattributes` names `t3models`. Git can't take filter commands from a repo itself, which is why this one step lives outside it.
Only `providerInstances.omniroute.config.customModels` is emptied; everything else is kept. The daemon refills the list after a restore.

## Development

```bash
python3 -m unittest discover -s tests
```

The code is the `t3_omniroute_sync` package (`python3 -m t3_omniroute_sync` also works; `sync.py` is a shim for running from a clone):

| Module | What |
| --- | --- |
| `cli` | argument parsing, entry point |
| `wizard` | first-run wizard, `--status`, `--link-only` |
| `config` | the daemon config file and model rules |
| `daemon` | `daemon` |
| `service` | `install-service`, service state |
| `doctor` | `doctor`, endpoint probe |
| `quota` | quota mapping, cache and local endpoint |
| `tui` | `config` editor and usage page |
| `omniroute`, `naming`, `files`, `ui`, `common` | OmniRoute API, model names, T3/Claude files, terminal helpers, constants |

The version lives only in `t3_omniroute_sync/__init__.py`.

## License

[MIT](LICENSE) © Anis Abdellatif
