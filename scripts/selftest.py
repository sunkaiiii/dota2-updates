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
import icons  # noqa: E402
import zh_source as zs  # noqa: E402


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

    # Texture aliases + icon mapping (pure, no network)
    aliases_vpk = sg.extract_texture_aliases(vpk)
    check("texture_alias_extract", len(aliases_vpk) >= 30 and aliases_vpk.get("chen_anoint") == "chen_holy_persuasion", f"{len(aliases_vpk)} aliases, chen_anoint={aliases_vpk.get('chen_anoint')}")
    apath = resolve_path(cfg.get("texture_alias_path", icons.DEFAULT_ALIAS_RELPATH))
    check("texture_alias_file", apath.exists(), str(apath))
    aliases = icons.load_aliases(apath)

    ab = icons.resolve_icon("abilities", "antimage_mana_break", aliases)
    check("icon_ability_direct", bool(ab) and ab["url"].endswith("/abilities/antimage_mana_break.png") and "fallback" not in ab, str(ab))
    ab_alias = icons.resolve_icon("abilities", "chen_anoint", aliases)
    check("icon_ability_alias", bool(ab_alias) and ab_alias["url"].endswith("/abilities/chen_holy_persuasion.png") and ab_alias.get("fallback", "").endswith("/abilities/chen_anoint.png"), str(ab_alias))
    check("icon_alias_slash_normalized", icons.clean_texture_name("consumables/seasonal_throw_snowball") == "seasonal_throw_snowball")
    it = icons.resolve_icon("items", "item_kaya_and_sange", aliases)
    check("icon_item", bool(it) and it["url"].endswith("/items/kaya_and_sange.png") and (it["width"], it["height"]) == (44, 32), str(it))
    hr = icons.resolve_icon("heroes", "npc_dota_hero_antimage", aliases)
    check("icon_hero", bool(hr) and hr["url"].endswith("/heroes/icons/antimage.png"), str(hr))
    skipped = [
        icons.resolve_icon("abilities", "special_bonus_unique_antimage", aliases),
        icons.resolve_icon("abilities", "npc_abilities_custom", aliases),
        icons.resolve_icon("items", "item_recipe_black_king_bar", aliases),
        icons.resolve_icon("items", "item_dark_carnival_game_mode/augment_cleanser", aliases),
        icons.resolve_icon("heroes", "DarkCarnival_HeroSelect", aliases),
        icons.resolve_icon("gameplay", "dark_carnival_game_mode", aliases),
        icons.resolve_icon("abilities", "../evil", aliases),
    ]
    check("icon_skips_non_icons", all(x is None for x in skipped), str(skipped))

    # Official Simplified Chinese localization source (pure parsing/diff/payload)
    check(
        "zh_path_filter",
        zs.is_schinese_loc_path("game/dota/pak01_dir/resource/localization/dark_carnival_game_mode_schinese.txt")
        and zs.is_schinese_loc_path("game/dota_addons/dark_carnival/resource/addon_schinese.txt")
        and not zs.is_schinese_loc_path("game/dota_addons/dark_carnival/resource/addon_tchinese.txt")
        and not zs.is_schinese_loc_path("game/dota/pak01_dir/resource/localization/abilities_english.txt"),
    )
    check("zh_file_label", zs.file_label("game/dota_addons/dark_carnival/resource/addon_schinese.txt") == "暗黑嘉年华附加内容", zs.file_label("game/dota_addons/dark_carnival/resource/addon_schinese.txt"))
    zh_old = (
        '"DarkCarnival_RecentChanges_Notes_2_Header" "2026年12月18日"\n'
        '"DarkCarnival_RecentChanges_Notes_2_1" "旧说明"\n'
        '"DOTA_Tooltip_Ability_demo_spell_amp_per_round" "%每个关卡技能增强："\n'
        '"DOTA_Tooltip_Removed" "旧词"\n'
    )
    zh_new = (
        '"DarkCarnival_RecentChanges_Notes_2_Header" "2026年12月18日"\n'
        '"DarkCarnival_RecentChanges_Notes_2_1" "修复了<font color=\'#fff\'>护盾</font>的问题<br>详情"\n'
        '"DarkCarnival_RecentChanges_Notes_2_2" "新增第二条说明"\n'
        '"DOTA_Tooltip_Ability_demo_spell_amp_per_round" "%每关技能增强："\n'
        '"DOTA_Tooltip_Ability_demo_new_label" "新标签"\n'
    )
    zh_payload = zs.build_zh_payload(
        "7046", "3ced221b95a7b6f71429328a80900bc7a54fe0fb", "2026-12-22T03:26:04Z",
        "2026-12-22T05:20:00Z",
        [{"path": "game/dota/pak01_dir/resource/localization/dark_carnival_game_mode_schinese.txt", "old": zh_old, "new": zh_new}],
    )
    bp.validate_subupdate(zh_payload, "zh_payload")
    zsec = zh_payload["sections"][0]
    zentries = {e["title"]: e for e in zsec["entries"]}
    zseries = zentries.get("暗黑嘉年华模式 · 更新说明（2026年12月18日）")
    zsingle = zentries.get("暗黑嘉年华模式 · 译名新增与修订")
    check("zh_category_and_source", zsec["category"] == "zh_localization" and zh_payload["source"] == zs.DEFAULT_REPO and zh_payload["importance"] == "minor")
    check(
        "zh_series_grouping",
        bool(zseries) and [c["text"] for c in zseries["changes"]] == ["旧说明 → 修复了护盾的问题 详情", "新增第二条说明"],
        str(zseries and zseries["changes"]),
    )
    check(
        "zh_singles_diff",
        bool(zsingle) and [(c["field"], c["text"]) for c in zsingle["changes"]]
        == [("新增", "新标签"), ("修订", "%每个关卡技能增强： → %每关技能增强："), ("移除", "旧词（已移除）")],
        str(zsingle and zsingle["changes"]),
    )
    check("zh_headline_counts", zh_payload["headline"].startswith("官方简体中文翻译更新：新增 2 条、修订 2 条、移除 1 条"), zh_payload["headline"])
    zh_noop = zs.build_zh_payload(
        "7046", "3ced221b95a7b6f71429328a80900bc7a54fe0fb", "2026-12-22T03:26:04Z", "2026-12-22T05:20:00Z",
        [{"path": "game/dota/pak01_dir/resource/localization/tips_schinese.txt", "old": '"a" "b"\n', "new": '// note\n"a" "b"\n'}],
    )
    bp.validate_subupdate(zh_noop, "zh_noop")
    check("zh_noop_trivial", zh_noop["importance"] == "trivial" and zh_noop["sections"] == [])

    # Regression: pointer_only zh items carry filename=None; accept must take
    # the pointer branch instead of failing on Path(None) as a payload item.
    import tempfile
    from types import SimpleNamespace
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        qpath = tdir / "queue.json"
        spath = tdir / "state.json"
        qpath.write_text(json.dumps({
            "items": [{
                "index": 0, "source": "zh_localization", "source_repo": zs.DEFAULT_REPO,
                "version": "7049", "filename": None, "mode": "pointer",
                "update_id": None, "last_sha": "1872be085c440a4a4b54695e1c0dd9fa38b7c184",
                "last_short_sha": "1872be08", "pointer_only": True, "model_required": False,
            }]
        }), encoding="utf-8")
        spath.write_text(json.dumps({"zh_source": {"last_processed_sha": "old"}}), encoding="utf-8")
        orig = (bp.QUEUE_PATH, bp.STATE_PATH, bp.run_git, bp.unpushed_count, bp.atomic_write_json)
        calls = []
        try:
            bp.QUEUE_PATH = qpath
            bp.STATE_PATH = spath

            def fake_run_git(args, *a, **k):
                calls.append(args)
                if args[:1] == ["status"]:
                    return SimpleNamespace(stdout=" M data/state.json\n", stderr="", returncode=0)
                if args[:1] == ["rev-parse"]:
                    return SimpleNamespace(stdout="abc123\n", stderr="", returncode=0)
                return SimpleNamespace(stdout="", stderr="", returncode=0)

            bp.run_git = fake_run_git
            bp.unpushed_count = lambda cfg: 0
            bp.atomic_write_json = lambda path, obj: Path(path).write_text(json.dumps(obj), encoding="utf-8")
            res = bp.accept_item(cfg, 0)
            st = json.loads(spath.read_text(encoding="utf-8"))
        finally:
            bp.QUEUE_PATH, bp.STATE_PATH, bp.run_git, bp.unpushed_count, bp.atomic_write_json = orig
    check(
        "pointer_only_accept_no_filename",
        res.get("status") == "ACCEPTED"
        and res.get("pointer_only") is True
        and res.get("filename") is None
        and st["zh_source"]["last_processed_sha"] == "1872be085c440a4a4b54695e1c0dd9fa38b7c184"
        and ["commit", "-m", "chore: advance zh localization pointer to 1872be08"] in calls,
        str(res),
    )

    ok = all(r["ok"] for r in results)
    print(json.dumps({"status": "OK" if ok else "FAILED", "elapsed_ms": int((time.time()-started)*1000), "checks": len(results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
