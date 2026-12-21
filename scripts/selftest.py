#!/usr/bin/env python3
"""Self-tests for the Phase 1 pipeline pieces (no network, no git writes).

Usage: ../.venv/bin/python scripts/selftest.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from common import load_config, resolve_path  # noqa: E402
from vpk import VpkArchive  # noqa: E402
import vdf_text  # noqa: E402
import sync_glossary as sg  # noqa: E402
import build_publish as bp  # noqa: E402


def main() -> int:
    started = time.time()
    cfg = load_config()
    results = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append({"name": name, "ok": bool(cond), "detail": detail})
        if not cond:
            raise AssertionError(f"{name}: {detail}")

    client = Path(os.path.expanduser(cfg["dota2_client_dir"]))
    vpk = VpkArchive(str(client / "game/dota/pak01_dir.vpk"))
    check("vpk_entries", len(vpk.entries) >= 400000, f"{len(vpk.entries)} entries, version {vpk.version}")
    en = [p for p in vpk.list_paths("resource/localization/") if p.endswith("_english.txt")]
    zh = [p for p in vpk.list_paths("resource/localization/") if p.endswith("_schinese.txt")]
    check("localization_counts", len(en) >= 28 and len(zh) >= 27, f"en={len(en)} zh={len(zh)}")

    t0 = time.time()
    toks_vdf = sg.tokens_with_vdf(vpk.read("resource/localization/dota_english.txt"))
    t_vdf = time.time() - t0
    toks_fb = vdf_text.flatten_tokens(vpk.read("resource/localization/dota_english.txt").decode("utf-8-sig"))
    check("vdf_dota_tokens", len(toks_vdf) >= 44000, f"{len(toks_vdf)} tokens in {t_vdf:.2f}s")
    check("fallback_parser_parity", set(toks_fb) == set(toks_vdf), f"fallback={len(toks_fb)} vs vdf={len(toks_vdf)}")

    gpath = resolve_path(cfg["glossary_path"])
    check("glossary_exists", gpath.exists(), str(gpath))
    g = json.loads(gpath.read_text(encoding="utf-8"))
    counts = g["meta"]["counts"]
    check("glossary_matched", counts["matched"] >= 146000, json.dumps(counts, ensure_ascii=False))
    key = g["normalized"].get("antimage_mana_break")
    check("normalized_lookup", key is not None and g["tokens"][key]["zh"] == "法力损毁", f"{key} -> {g['tokens'].get(key, {}).get('zh')}")
    check("entity_hero_lookup", g["entities"].get("npc_dota_hero_antimage", {}).get("zh") == "敌法师")
    check("entity_item_lookup", g["entities"].get("item_blink", {}).get("zh") == "闪烁匕首")

    # Schema validation behaviour
    good = {
        "update_id": "9999-abc1234", "short_sha": "abc1234", "commit_time_utc": "2026-12-20T00:00:00Z",
        "processed_time_utc": "2026-12-21T00:00:00Z", "importance": "trivial",
        "headline": "test", "commits": ["abc1234"], "sections": [],
    }
    bp.validate_subupdate(good)
    bad = dict(good, importance="minor")
    try:
        bp.validate_subupdate(bad)
        check("schema_rejects_empty_nontrivial", False, "should have failed")
    except bp.ValidationError:
        check("schema_rejects_empty_nontrivial", True, "minor without sections rejected")

    ok = all(r["ok"] for r in results)
    print(json.dumps({"status": "OK" if ok else "FAILED", "elapsed_ms": int((time.time()-started)*1000), "checks": len(results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
