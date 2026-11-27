"""Model display names and reasoning-level grouping for T3 Code."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from .common import EFFORT_LABELS, EFFORT_ORDER, PROVIDER_LABELS, PROVIDER_SHORT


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
