"""The first-run wizard, `--status` and `--link-only`."""
from __future__ import annotations

import argparse
import os
from typing import Dict, List, Tuple

from .common import DAEMON_CONFIG, DEFAULT_PORT, DISPLAY_NAME, EFFORT_ORDER, INSTANCE_ID, OmniRouteError, T3_SETTINGS_PATH, TAG_STYLES, UserAbort
from .ui import Item, ask, ask_secret, bold, checklist, confirm, dim, green, mask, red, step, yellow
from .omniroute import fetch_models, normalize_url
from .naming import build_entries, pretty_name, provider_label, provider_of, split_effort, tagged_name
from .files import backup_file, build_instance, link_shared_assets, read_json, saved_connection, share_settings, write_claude_home, write_json_atomic
from .config import load_config, matches_any, save_config, split_list
from .doctor import endpoint_url, probe_endpoint, token_command
from .service import service_state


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
    running, desc = service_state()
    print(f"Service: {desc}" + ("" if running else "  (start it: t3-omniroute-sync install-service --start)"))
    ok, msg = probe_endpoint(cfg)
    print(f"Quota endpoint: {endpoint_url(cfg)}  {msg}")
    print(f"  Token: {token_command()}")
    print("  Add it once in T3 Code: Settings → Providers → Usage providers → Add HTTP source (URL + token).")
    print("  Edit the config: t3-omniroute-sync config · check everything: t3-omniroute-sync doctor")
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
