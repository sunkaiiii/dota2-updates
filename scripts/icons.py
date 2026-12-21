#!/usr/bin/env python3
"""Resolve patch entry internal names to Valve's official Dota 2 web CDN icons.

Design
------
* Deterministic and offline: no network I/O at build time. The browser loads
  icons with ``loading="lazy"``; the template's ``onerror`` handler removes the
  ``<img>`` on 404/network failure, so entries whose icon is not published on
  the CDN (event relics, custom-mode items, unreleased facets, ...) degrade to
  plain text with no broken-image UI.
* ``cache/texture_alias.json`` (written by ``sync_glossary.py``) maps internal
  ability names to their explicit ``AbilityTextureName`` when the script
  reuses another ability's icon. The alias is tried first, then the raw
  internal name via ``data-fallback``.

URL patterns (verified against cdn.cloudflare / cdn.fastly.steamstatic.com):
  abilities/<texture>.png    - ability texture alias, else internal name
  items/<name>.png           - internal name with leading ``item_`` stripped
  heroes/icons/<short>.png   - internal name with leading ``npc_dota_hero_`` stripped
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DEFAULT_CDN_BASE = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react"
DEFAULT_ALIAS_RELPATH = "../cache/texture_alias.json"

_SAFE = re.compile(r"^[a-z0-9_]+$")
_RAW_SAFE = re.compile(r"^[A-Za-z0-9_./-]+$")

# Rendered pixel sizes (native-resolution multiples of the CDN assets):
# ability 128x128 -> 32, hero icon 32x32 -> 32, item 88x64 -> 44x32.
ICON_SIZES = {
    "ability": (32, 32),
    "hero": (32, 32),
    "item": (44, 32),
}


def clean_texture_name(value: object) -> str | None:
    """Normalize an AbilityTextureName to a bare lowercase CDN file stem."""
    if not isinstance(value, str):
        return None
    name = value.strip().replace("\\", "/").split("/")[-1].lower()
    return name if _SAFE.match(name) else None


def load_aliases(path: str | Path) -> dict[str, str]:
    """Load alias -> texture map; missing/corrupt file degrades to {}."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if isinstance(data, dict) and isinstance(data.get("aliases"), dict):
        data = data["aliases"]
    if not isinstance(data, dict):
        return {}
    aliases: dict[str, str] = {}
    for key, value in data.items():
        k = str(key).strip().lower()
        v = clean_texture_name(value)
        if _SAFE.match(k) and v and v != k:
            aliases[k] = v
    return aliases


def resolve_icon(
    category: str | None,
    internal_name: str | None,
    aliases: dict[str, str] | None = None,
    cdn_base: str = DEFAULT_CDN_BASE,
) -> dict | None:
    """Return {kind, url, fallback?, width, height} or None when no icon applies.

    Only names whose shape matches a real game asset get an <img>; guaranteed
    non-icon entries (game modes, loc tokens, containers like
    ``npc_abilities_custom``, talent placeholders ``special_bonus_*``, recipe
    scrolls, namespaced custom items) are skipped so the browser never issues
    pointless requests for them.
    """
    if not isinstance(internal_name, str):
        return None
    raw = internal_name.strip().lower()
    if (
        not raw
        or not _RAW_SAFE.match(raw)
        or ".." in raw
        or raw.startswith("/")
        or "//" in raw
    ):
        return None
    base = (cdn_base or DEFAULT_CDN_BASE).rstrip("/")

    kind: str | None = None
    primary: str | None = None
    fallback: str | None = None

    if raw.startswith("item_"):
        name = raw[len("item_"):]
        if _SAFE.match(name) and not name.startswith("recipe_"):
            kind = "item"
            primary = f"{base}/items/{name}.png"
    elif raw.startswith("npc_dota_hero_"):
        short = raw[len("npc_dota_hero_"):]
        if _SAFE.match(short):
            kind = "hero"
            primary = f"{base}/heroes/icons/{short}.png"
    elif category == "abilities":
        if _SAFE.match(raw) and not raw.startswith(("special_bonus_", "npc_")):
            kind = "ability"
            alias = (aliases or {}).get(raw)
            if alias and _SAFE.match(alias):
                primary = f"{base}/abilities/{alias}.png"
                fallback = f"{base}/abilities/{raw}.png"
            else:
                primary = f"{base}/abilities/{raw}.png"

    if not kind or not primary:
        return None
    width, height = ICON_SIZES[kind]
    icon = {"kind": kind, "url": primary, "width": width, "height": height}
    if fallback and fallback != primary:
        icon["fallback"] = fallback
    return icon
