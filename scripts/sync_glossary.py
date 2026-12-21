#!/usr/bin/env python3
"""Build the local zh/en Dota 2 glossary from the installed client VPK.

Primary source : game/dota/pak01_dir.vpk  (*_english.txt / *_schinese.txt)
Supplement     : dota2.com datafeed (hero list / item list, schinese+english)

Output (NOT tracked by git, lives outside site/):
  ../cache/glossary.json        full glossary + normalized index + entities
  ../cache/glossary_report.json build report with coverage details

Usage: sync_glossary.py [--force-fallback] [--no-datafeed]
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    append_heartbeat,
    atomic_write_json,
    atomic_write_text,
    fmt_utc,
    load_config,
    resolve_path,
    run_git,
    utc_now,
)
from vpk import VpkArchive  # noqa: E402
import vdf_text  # noqa: E402
from icons import clean_texture_name  # noqa: E402

try:
    import vdf as _vdf_mod  # type: ignore
except Exception:  # pragma: no cover
    _vdf_mod = None

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover
    requests = None

LOC_PREFIX = "resource/localization/"
NPC_PREFIX = "scripts/npc/"
DATAFEED_BASE = "https://www.dota2.com/datafeed"
SS_RE = re.compile(r'^\s*"((?:[^"\\]|\\.)+)"\s+"((?:[^"\\]|\\.)*)"\s*$', re.M)
# Ability blocks declare {"<ability_name>" { ... "AbilityTextureName" "<texture>" ... }}.
# AbilityTextureName sits at the top of the block before any nested sub-block.
TEXTURE_ALIAS_RE = re.compile(
    r'"([A-Za-z0-9_]+)"\s*\{([^{}]*?)"AbilityTextureName"\s+"([^"]+)"', re.S
)


class TokenParseError(RuntimeError):
    pass


def leaves(obj, out: dict[str, str]) -> dict[str, str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict):
                leaves(v, out)
            else:
                out[str(k)] = "" if v is None else str(v)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (tuple, list)) and len(item) == 2:
                out[str(item[0])] = "" if item[1] is None else str(item[1])
    return out


def tokens_with_vdf(raw: bytes) -> dict[str, str]:
    if _vdf_mod is None:
        raise TokenParseError("vdf module not installed")
    text = raw.decode("utf-8-sig", "replace")
    doc = _vdf_mod.loads(text)
    if not isinstance(doc, dict) or not doc:
        raise TokenParseError("vdf returned empty document")
    out: dict[str, str] = {}
    for root_key, root_val in doc.items():
        if isinstance(root_val, dict) and isinstance(root_val.get("Tokens"), dict):
            leaves(root_val["Tokens"], out)
        elif isinstance(root_val, dict):
            leaves(root_val, out)
        else:
            out[str(root_key)] = str(root_val)
    out.pop("Language", None)
    return out


def tokens_with_fallback(raw: bytes) -> dict[str, str]:
    text = raw.decode("utf-8-sig", "replace")
    return vdf_text.flatten_tokens(text)


def regex_count(raw: bytes) -> int:
    return len(SS_RE.findall(raw.decode("utf-8-sig", "replace")))


def parse_localization_file(raw: bytes, force_fallback: bool = False) -> tuple[dict[str, str], str]:
    """Parse one localization file. Prefer vdf; fall back if it fails validation."""
    if not force_fallback:
        try:
            toks = tokens_with_vdf(raw)
            rc = regex_count(raw)
            # vdf must return a non-empty token map and be at least as complete
            # as a conservative regex count (vdf normally returns >= regex count).
            if toks and len(toks) >= int(rc * 0.90):
                return toks, "vdf"
        except Exception:
            pass
    toks = tokens_with_fallback(raw)
    if not toks:
        raise TokenParseError("fallback parser produced no tokens")
    return toks, "fallback"


def http_get_json(url: str, timeout: int = 25, retries: int = 3) -> dict:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            if requests is not None:
                resp = requests.get(url, timeout=timeout, headers={"User-Agent": "dota2-updates-glossary/1.0"})
                resp.raise_for_status()
                return resp.json()
            from urllib.request import Request, urlopen

            req = Request(url, headers={"User-Agent": "dota2-updates-glossary/1.0"})
            with urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}")


def fetch_datafeed(cache_dir: Path, no_datafeed: bool) -> dict:
    cache_dir.mkdir(parents=True, exist_ok=True)
    result = {"ok": False, "heroes": [], "items": [], "errors": []}
    if no_datafeed:
        result["errors"].append("disabled by --no-datafeed")
        # try existing caches
        for key, name in (("heroes", "herolist_schinese.json"), ("items", "itemlist_schinese.json")):
            p = cache_dir / name
            if p.exists():
                try:
                    result[key] = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    pass
        result["ok"] = bool(result["heroes"] or result["items"])
        return result
    endpoints = {
        "heroes": f"{DATAFEED_BASE}/herolist?language=schinese",
        "heroes_en": f"{DATAFEED_BASE}/herolist?language=english",
        "items": f"{DATAFEED_BASE}/itemlist?language=schinese",
        "items_en": f"{DATAFEED_BASE}/itemlist?language=english",
    }
    raw: dict[str, dict] = {}
    for key, url in endpoints.items():
        try:
            data = http_get_json(url)
            raw[key] = data
            atomic_write_json(cache_dir / f"{key}.json", data)
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"{key}: {exc}")
            cached = cache_dir / f"{key}.json"
            if cached.exists():
                try:
                    raw[key] = json.loads(cached.read_text(encoding="utf-8"))
                except Exception:
                    pass
    try:
        zh_heroes = raw["heroes"]["result"]["data"]["heroes"]
        en_by_id = {h["id"]: h for h in raw.get("heroes_en", {}).get("result", {}).get("data", {}).get("heroes", [])}
        result["heroes"] = [
            {
                "id": h["id"],
                "name": h["name"],
                "zh": h.get("name_loc"),
                "en": en_by_id.get(h["id"], {}).get("name_loc") or h.get("name_english_loc"),
            }
            for h in zh_heroes
        ]
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"heroes parse: {exc}")
    try:
        zh_items = raw["items"]["result"]["data"]["itemabilities"]
        en_by_id = {
            i["id"]: i
            for i in raw.get("items_en", {}).get("result", {}).get("data", {}).get("itemabilities", [])
        }
        result["items"] = [
            {
                "id": i["id"],
                "name": i["name"],
                "zh": i.get("name_loc"),
                "en": en_by_id.get(i["id"], {}).get("name_loc") or i.get("name_english_loc"),
            }
            for i in zh_items
        ]
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"items parse: {exc}")
    result["ok"] = not result["errors"]
    return result


PREFIXES = (
    "dota_tooltip_ability_item_",
    "dota_tooltip_ability_",
    "dota_tooltip_modifier_item_",
    "dota_tooltip_modifier_",
    "dota_tooltip_item_",
    "dota_tooltip_",
    "ability_item_",
    "ability_",
    "modifier_item_",
    "modifier_",
    "item_",
)
MIN_ALIAS_LEN = 4


def normalized_aliases(token_key: str) -> list[str]:
    low = token_key.lower()
    aliases = [low]
    s = low
    changed = True
    while changed:
        changed = False
        for pref in PREFIXES:
            if s.startswith(pref) and len(s) > len(pref):
                s = s[len(pref):]
                aliases.append(s)
                changed = True
                break
    # also strip hero prefix for raw hero-style keys
    if low.startswith("npc_dota_hero_") and len(low) > len("npc_dota_hero_"):
        aliases.append(low[len("npc_dota_hero_"):])
    seen: list[str] = []
    for a in aliases:
        if a and a not in seen and (len(a) >= MIN_ALIAS_LEN or a == low):
            seen.append(a)
    return seen


def get_client_version(client_dir: Path) -> str:
    steam_inf = client_dir / "game" / "dota" / "steam.inf"
    if not steam_inf.exists():
        return "unknown"
    for line in steam_inf.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("ClientVersion="):
            return line.split("=", 1)[1].strip()
    return "unknown"


def extract_texture_aliases(vpk: VpkArchive) -> dict[str, str]:
    """Collect ability -> AbilityTextureName aliases from VPK npc scripts.

    Only names that differ from the ability's own internal name are kept;
    texture values are reduced to their bare file stem (e.g.
    ``consumables/seasonal_throw_snowball`` -> ``seasonal_throw_snowball``).
    """
    aliases: dict[str, str] = {}
    paths = sorted(p for p in vpk.list_paths(NPC_PREFIX) if p.endswith(".txt"))
    for path in paths:
        try:
            text = vpk.read(path).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            continue
        if "AbilityTextureName" not in text:
            continue
        for m in TEXTURE_ALIAS_RE.finditer(text):
            key = m.group(1).lower()
            tex = clean_texture_name(m.group(3))
            if tex and key != tex:
                aliases[key] = tex
    return dict(sorted(aliases.items()))


def build_glossary(cfg: dict, force_fallback: bool = False, no_datafeed: bool = False) -> dict:
    client_dir = Path(os.path.expanduser(cfg["dota2_client_dir"]))
    dir_vpk = client_dir / "game" / "dota" / "pak01_dir.vpk"
    if not dir_vpk.exists():
        raise FileNotFoundError(f"VPK not found: {dir_vpk}")
    vpk = VpkArchive(str(dir_vpk))
    en_paths = [p for p in vpk.list_paths(LOC_PREFIX) if p.endswith("_english.txt")]
    zh_paths = [p for p in vpk.list_paths(LOC_PREFIX) if p.endswith("_schinese.txt")]
    if len(en_paths) < 28 or len(zh_paths) < 27:
        raise RuntimeError(
            f"localization file count below baseline: en={len(en_paths)} zh={len(zh_paths)}"
        )

    tokens: dict[str, dict] = {}
    per_file: list[dict] = []
    parser_counts = {"vdf": 0, "fallback": 0}
    zh_path_set = set(zh_paths)
    duplicate_keys = 0

    for en_path in en_paths:
        stem = os.path.basename(en_path)[: -len("_english.txt")]
        zh_path = en_path[: -len("_english.txt")] + "_schinese.txt"
        en_toks, en_parser = parse_localization_file(vpk.read(en_path), force_fallback)
        zh_toks: dict[str, str] = {}
        zh_parser = "missing"
        if zh_path in zh_path_set:
            zh_toks, zh_parser = parse_localization_file(vpk.read(zh_path), force_fallback)
        parser_counts[en_parser] = parser_counts.get(en_parser, 0) + 1
        if zh_parser != "missing":
            parser_counts[zh_parser] = parser_counts.get(zh_parser, 0) + 1
        matched = 0
        en_only = 0
        for key, en_val in en_toks.items():
            zh_val = zh_toks.get(key)
            if zh_val is not None:
                matched += 1
                entry = {"en": en_val, "zh": zh_val, "translated": True, "file": stem}
            else:
                en_only += 1
                entry = {"en": en_val, "zh": None, "translated": False, "file": stem}
            if key in tokens:
                duplicate_keys += 1
                # Prefer a translated entry where available.
                if not tokens[key].get("translated") and entry["translated"]:
                    tokens[key] = entry
            else:
                tokens[key] = entry
        zh_only = len(set(zh_toks) - set(en_toks))
        per_file.append(
            {
                "stem": stem,
                "en": len(en_toks),
                "zh": len(zh_toks),
                "matched": matched,
                "en_only": en_only,
                "zh_only": zh_only,
                "parser_en": en_parser,
                "parser_zh": zh_parser,
            }
        )

    total_en = sum(f["en"] for f in per_file)
    total_zh = sum(f["zh"] for f in per_file)
    total_matched = sum(f["matched"] for f in per_file)
    total_en_only = sum(f["en_only"] for f in per_file)
    total_zh_only = sum(f["zh_only"] for f in per_file)

    # Validation: every file must be parsed, with coverage matching baseline.
    if total_matched < 146000 or total_en_only > 2000:
        raise RuntimeError(
            f"glossary validation failed: matched={total_matched} en_only={total_en_only}"
        )

    normalized: dict[str, str] = {}
    for key in sorted(tokens):
        for alias in normalized_aliases(key):
            if alias not in normalized:
                normalized[alias] = key

    # Datafeed supplement: heroes/items internal names -> localized names.
    df = fetch_datafeed(resolve_path(cfg["work_dir"]).parent / "datafeed", no_datafeed)
    entities: dict[str, dict] = {}

    def add_entity(name: str | None, short: str | None, zh: str | None, en: str | None, kind: str) -> None:
        if not name:
            return
        rec = {"zh": zh, "en": en, "kind": kind}
        entities[name.lower()] = rec
        if short and len(short) >= 3:
            entities.setdefault(short.lower(), rec)

    for h in df.get("heroes", []):
        name = h.get("name")
        short = name.replace("npc_dota_hero_", "") if isinstance(name, str) else None
        add_entity(name, short, h.get("zh"), h.get("en"), "hero")
    for it in df.get("items", []):
        name = it.get("name")
        short = name.replace("item_", "") if isinstance(name, str) and name.startswith("item_") else None
        add_entity(name, short, it.get("zh"), it.get("en"), "item")

    texture_aliases = extract_texture_aliases(vpk)
    client_version = get_client_version(client_dir)
    meta = {
        "schema": 1,
        "built_at_utc": fmt_utc(utc_now()),
        "client_version": client_version,
        "vdf_library": getattr(_vdf_mod, "__version__", None) if _vdf_mod else None,
        "parser_counts": parser_counts,
        "localization_files": {"english": len(en_paths), "schinese": len(zh_paths)},
        "counts": {
            "english_tokens": total_en,
            "schinese_tokens": total_zh,
            "matched": total_matched,
            "en_only": total_en_only,
            "zh_only": total_zh_only,
            "unique_keys": len(tokens),
            "duplicate_keys_merged": duplicate_keys,
            "normalized_aliases": len(normalized),
            "entities": len(entities),
            "texture_aliases": len(texture_aliases),
        },
        "datafeed": {
            "ok": df.get("ok", False),
            "heroes": len(df.get("heroes", [])),
            "items": len(df.get("items", [])),
            "errors": df.get("errors", []),
        },
        "missing_schinese_files": sorted(
            os.path.basename(p).replace("_english.txt", "")
            for p in en_paths
            if p.replace("_english.txt", "_schinese.txt") not in zh_path_set
        ),
    }
    glossary = {
        "meta": meta,
        "tokens": tokens,
        "normalized": normalized,
        "entities": entities,
    }
    report = {
        **meta,
        "files": per_file,
        "en_only_by_file": {f["stem"]: f["en_only"] for f in per_file if f["en_only"]},
        "en_only_samples": [k for k, v in tokens.items() if not v["translated"]][:50],
        "untranslated_count": sum(1 for v in tokens.values() if not v["translated"]),
    }
    return {
        "glossary": glossary,
        "report": report,
        "texture_aliases": texture_aliases,
    }


def main(argv: list[str]) -> int:
    started = time.time()
    cfg = load_config()
    force_fallback = "--force-fallback" in argv
    no_datafeed = "--no-datafeed" in argv
    status = "ERROR"
    error = None
    try:
        out = build_glossary(cfg, force_fallback=force_fallback, no_datafeed=no_datafeed)
        glossary_path = resolve_path(cfg["glossary_path"])
        report_path = resolve_path(cfg["glossary_report_path"])
        alias_path = resolve_path(cfg.get("texture_alias_path", "../cache/texture_alias.json"))
        glossary_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(glossary_path, json.dumps(out["glossary"], ensure_ascii=False, separators=(",", ":")))
        atomic_write_json(report_path, out["report"])
        atomic_write_json(alias_path, out["texture_aliases"])
        meta = out["glossary"]["meta"]
        status = "OK"
        print(json.dumps({
            "status": status,
            "glossary_path": str(glossary_path),
            "bytes": glossary_path.stat().st_size,
            "texture_alias_path": str(alias_path),
            "texture_aliases": len(out["texture_aliases"]),
            "counts": meta["counts"],
            "parser_counts": meta["parser_counts"],
            "datafeed": meta["datafeed"],
            "client_version": meta["client_version"],
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        error = str(exc)
        print(f"sync_glossary failed: {exc}", file=sys.stderr)
        return 1
    finally:
        append_heartbeat(cfg, "sync_glossary", started, status, error=error)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
