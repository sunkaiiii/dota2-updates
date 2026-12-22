#!/usr/bin/env python3
"""Deterministic preprocessing for the Dota 2 update tracker.

Responsibilities
----------------
1. Detect unpushed local commits in site/ BEFORE talking to upstream and trigger
   a push retry (build_publish.py --push-only) if any exist.
2. Cheap upstream check (git ls-remote); NO_UPDATES when nothing new.
3. Fetch, enumerate new commits in chronological order, group by ClientVersion,
   classify trivial vs non-trivial after the path whitelist.
4. Trivial groups      -> deterministic payload (no model needed).
   Non-trivial groups  -> cleaned diff bundle + glossary hits (+ Map-Reduce
                          chunks when large) for the model to analyze.
5. Enforce per-run cap on non-trivial versions (default 3); defer the rest.
6. Write cache/work/queue.json and per-item files; never modifies site/data or
   state pointers (build_publish.py does that after validation).

Usage:
  extract.py [--baseline-sha SHA]   (--baseline-sha overrides state for dry tests)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    SITE_ROOT,
    append_heartbeat,
    atomic_write_json,
    atomic_write_text,
    fmt_utc,
    load_config,
    parse_utc,
    resolve_path,
    run_git,
    utc_now,
)
import zh_source  # noqa: E402

PATCHES_DIR = SITE_ROOT / "data" / "patches"
STATE_PATH = SITE_ROOT / "data" / "state.json"
HISTORY_PATH = Path(__file__).resolve().parent.parent / "data" / "_history.json"  # unused placeholder

# ---------------------------------------------------------------------------
# Whitelist / noise policy (documented in README/report)
# ---------------------------------------------------------------------------
# Excluded noise (even if they look text-like):
#   manifests/*, game/dota/pak01_dir.txt, *readonly_tools_asset_info.txt,
#   DumpSource2/*, *_strings.txt (engine/network/server/client diagnostics),
#   everything binary/media.
# Included substantive:
#   scripts/npc/**, scripts/**/*.vdata*, localization *_english.txt
#   (pak01_dir + addons), patchnotes/**.

NOISE_PATH_PREFIXES = ("manifests/", "DumpSource2/")
NOISE_PATH_SUFFIXES = ("_strings.txt",)
NOISE_BASENAMES = ("pak01_dir.txt",)


def classify_path(path: str) -> str | None:
    """Return whitelist category, or None if the path is noise / not tracked."""
    if path in ("game/dota/steam.inf",):
        return None
    if path.startswith(NOISE_PATH_PREFIXES):
        return None
    if path.endswith(NOISE_PATH_SUFFIXES):
        return None
    if os.path.basename(path) in NOISE_BASENAMES:
        return None
    if "readonly_tools_asset_info" in path:
        return None
    if path.endswith("_english.txt") and (
        path.startswith("game/dota/pak01_dir/resource/localization/")
        or "/resource/" in path
    ):
        return "localization"
    if "/scripts/npc/" in path and path.endswith((".txt", ".vdata", ".vdata_c")):
        return "scripts_npc"
    if path.startswith(("game/dota/pak01_dir/scripts/", "game/dota_addons/")) and path.endswith(
        (".vdata", ".vdata_c", ".vdata_c.txt")
    ):
        return "vdata"
    if path.startswith("game/dota/pak01_dir/patchnotes/"):
        return "patchnotes"
    return None


def is_noise_path(path: str) -> bool:
    if path.startswith(NOISE_PATH_PREFIXES):
        return True
    if path.endswith(NOISE_PATH_SUFFIXES):
        return True
    if os.path.basename(path) in NOISE_BASENAMES:
        return True
    if "readonly_tools_asset_info" in path:
        return True
    return False


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def git_show_text(repo: Path, sha: str, path: str, cfg: dict) -> str:
    proc = run_git(["show", f"{sha}:{path}"], repo, cfg)
    return proc.stdout if proc.returncode == 0 else ""


def client_version_at(repo: Path, sha: str, cfg: dict) -> str | None:
    text = git_show_text(repo, sha, "game/dota/steam.inf", cfg)
    for line in text.splitlines():
        if line.startswith("ClientVersion="):
            return line.split("=", 1)[1].strip()
    return None


def commit_info(repo: Path, sha: str, cfg: dict) -> dict:
    out = run_git(
        ["show", "-s", "--format=%H%x1f%h%x1f%cI%x1f%ct%x1f%s", sha], repo, cfg, check=True
    ).stdout.strip()
    full, short, ciso, cts, subject = out.split("\x1f", 4)
    return {
        "sha": full,
        "short_sha": short,
        "commit_time_utc": fmt_utc(parse_utc(ciso)),
        "commit_ts": int(cts),
        "subject": subject,
    }


def changed_files(repo: Path, base: str, head: str, cfg: dict) -> list[dict]:
    if base == head:
        return []
    proc = run_git(
        ["diff", "--name-status", "--no-renames", base, head], repo, cfg, check=True
    )
    files = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        status, path = line.split("\t", 1)
        files.append({"status": status, "path": path})
    return files


def file_diff(repo: Path, base: str, head: str, path: str, cfg: dict) -> str:
    proc = run_git(
        ["diff", "--no-color", "--no-ext-diff", "--unified=3", base, head, "--", path],
        repo,
        cfg,
    )
    return proc.stdout


def diff_stat(repo: Path, base: str, head: str, paths: list[str], cfg: dict) -> tuple[int, int]:
    if not paths or base == head:
        return 0, 0
    proc = run_git(
        ["diff", "--numstat", "--no-renames", base, head, "--", *paths], repo, cfg
    )
    adds = dels = 0
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        a, d = parts[0], parts[1]
        adds += int(a) if a.isdigit() else 0
        dels += int(d) if d.isdigit() else 0
    return adds, dels


# ---------------------------------------------------------------------------
# Glossary hit extraction
# ---------------------------------------------------------------------------
TOKEN_RE = re.compile(r"\bDOTA_[A-Za-z0-9_]{3,}\b")
IDENT_RE = re.compile(r"\b(?:npc_dota_hero_[a-z0-9_]+|item_[a-z0-9_]+)\b")
WORD_RE = re.compile(r"\b[a-z][a-z0-9_]{4,}\b")


def load_glossary(cfg: dict) -> dict:
    path = resolve_path(cfg["glossary_path"])
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def collect_glossary_hits(texts: list[str], glossary: dict, limit: int = 350) -> list[dict]:
    if not glossary:
        return []
    tokens = glossary.get("tokens", {})
    normalized = glossary.get("normalized", {})
    entities = glossary.get("entities", {})
    hits: list[dict] = []
    seen: set[str] = set()

    def add(token_key: str | None, kind: str, matched: str) -> None:
        if not token_key or token_key in seen:
            return
        rec = tokens.get(token_key)
        if rec is None:
            return
        seen.add(token_key)
        hits.append(
            {
                "token_key": token_key,
                "matched": matched,
                "kind": kind,
                "en": rec.get("en"),
                "zh": rec.get("zh"),
                "translated": bool(rec.get("translated")),
                "file": rec.get("file"),
            }
        )

    for text in texts:
        # 1) exact token keys
        for m in TOKEN_RE.findall(text):
            if m in tokens:
                add(m, "token", m)
            else:
                k = normalized.get(m.lower())
                add(k, "token_ci", m)
        # 2) internal entity names (heroes / items) from datafeed + tokens
        for m in IDENT_RE.findall(text):
            ent = entities.get(m.lower())
            if ent:
                # find a token key backing it if any; keep entity hit inline
                key = f"@{m.lower()}"
                if key not in seen:
                    seen.add(key)
                    hits.append(
                        {
                            "token_key": None,
                            "matched": m,
                            "kind": "entity",
                            "en": ent.get("en"),
                            "zh": ent.get("zh"),
                            "translated": bool(ent.get("zh")),
                            "file": None,
                        }
                    )
            else:
                k = normalized.get(m.lower())
                if k is None and m.lower().startswith("item_"):
                    k = normalized.get(m.lower()[5:])
                if k is None and m.lower().startswith("npc_dota_hero_"):
                    k = normalized.get(m.lower()[len("npc_dota_hero_"):])
                add(k, "entity_token", m)
        # 3) normalized aliases for underscore identifiers (ability/unit names)
        if len(hits) < limit:
            for m in WORD_RE.findall(text):
                if "_" not in m:
                    continue
                k = normalized.get(m)
                if k:
                    add(k, "normalized", m)
        if len(hits) >= limit:
            break
    return hits[:limit]


# ---------------------------------------------------------------------------
# Work dirs
# ---------------------------------------------------------------------------

def work_dirs(cfg: dict) -> dict:
    work = resolve_path(cfg["work_dir"])
    dirs = {
        "work": work,
        "bundles": work / "bundles",
        "chunks": work / "chunks",
        "payloads": work / "payloads",
        "trivial": work / "trivial",
        "zh": work / "zh",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def clear_work_items(cfg: dict, dirs: dict) -> None:
    """Remove previous run's bundle/payload artifacts (keep nothing stale)."""
    for key in ("bundles", "chunks", "payloads", "trivial", "zh"):
        base = dirs[key]
        if base.exists():
            for p in sorted(base.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
                elif p.is_dir():
                    try:
                        p.rmdir()
                    except OSError:
                        pass
        base.mkdir(parents=True, exist_ok=True)


def load_state(state_override: str | None = None) -> dict:
    state = {"last_processed_sha": None, "last_version": None}
    if STATE_PATH.exists():
        try:
            state.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    if state_override:
        state["last_processed_sha"] = state_override
    return state


def existing_patches() -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not PATCHES_DIR.exists():
        return out
    for p in sorted(PATCHES_DIR.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out[p.name] = {
            "filename": p.name,
            "version": doc.get("version"),
            "update_ids": [u.get("update_id") for u in doc.get("updates", [])],
            "times": [u.get("commit_time_utc") for u in doc.get("updates", [])],
        }
    return out


def next_filename(
    version: str,
    patches: dict[str, dict],
    latest_filename: str | None,
    planned: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return (filename, mode). Append if version matches the latest file; suffix on rollback."""
    planned = planned or {}
    if version in planned:
        return planned[version], "append"
    if latest_filename and latest_filename in patches and patches[latest_filename]["version"] == version:
        return latest_filename, "append"
    direct = f"{version}.json"
    if direct not in patches:
        return direct, "create"
    # Non-contiguous version regression -> suffixed file e.g. 7044-2.json
    n = 2
    while f"{version}-{n}.json" in patches:
        n += 1
    return f"{version}-{n}.json", "create"


def latest_patch_filename(patches: dict[str, dict], state: dict) -> str | None:
    # Prefer the file with the newest update timestamp (a zh-source item may
    # have created the newest version file before the primary source caught up).
    best = None
    best_t = ""
    for filename, meta in patches.items():
        for t in meta.get("times") or []:
            if t and t > best_t:
                best_t = t
                best = filename
    if best:
        return best
    last_version = state.get("last_version")
    if last_version:
        fn = f"{last_version}.json"
        if fn in patches:
            return fn
    return None


# ---------------------------------------------------------------------------
# Bundle builder
# ---------------------------------------------------------------------------

def build_bundle(
    cfg: dict,
    repo: Path,
    item: dict,
    base: str,
    head: str,
    glossary: dict,
    dirs: dict,
) -> dict:
    """Build the analysis bundle for one non-trivial version group.

    No diff text is discarded: when the total whitelist diff exceeds the
    Map-Reduce threshold, every file diff is split (at line boundaries) across
    bounded chunk files so the whole change set is readable chunk by chunk.
    """
    wl_files = item["wl_files"]
    per_file = []
    texts_for_hits = []
    total_chars = 0
    for finfo in wl_files:
        path = finfo["path"]
        raw = file_diff(repo, base, head, path, cfg)
        if not raw.strip():
            continue
        total_chars += len(raw)
        cat = classify_path(path) or "other"
        per_file.append(
            {
                "path": path,
                "category": cat,
                "status": finfo["status"],
                "chars": len(raw),
                "diff": raw,
            }
        )
        texts_for_hits.append(raw)
    hits = collect_glossary_hits(texts_for_hits, glossary)
    threshold = int(cfg.get("map_reduce_threshold_chars", 30000))
    map_reduce = total_chars > threshold
    chunk_meta: list[dict] = []
    if map_reduce:
        chunk_limit = max(6000, threshold // 2)
        chunk_dir = dirs["chunks"] / item["filename"].replace(".json", "")
        chunk_dir.mkdir(parents=True, exist_ok=True)

        # Split every file diff into line-bounded segments <= chunk_limit.
        segments: list[dict] = []
        for f in per_file:
            lines = f["diff"].splitlines(keepends=True)
            if f["chars"] <= chunk_limit:
                segments.append({"path": f["path"], "category": f["category"], "text": f["diff"], "part": 1, "parts": 1})
                continue
            parts: list[str] = []
            buf: list[str] = []
            blen = 0
            for ln in lines:
                if buf and blen + len(ln) > chunk_limit:
                    parts.append("".join(buf))
                    buf, blen = [], 0
                buf.append(ln)
                blen += len(ln)
            if buf:
                parts.append("".join(buf))
            for pi, ptxt in enumerate(parts, 1):
                segments.append({"path": f["path"], "category": f["category"], "text": ptxt, "part": pi, "parts": len(parts)})

        chunks: list[dict] = []
        cur: list[dict] = []
        cur_len = 0
        for seg in segments:
            if cur and cur_len + len(seg["text"]) > chunk_limit:
                chunks.append({"segments": cur, "chars": cur_len})
                cur, cur_len = [], 0
            cur.append(seg)
            cur_len += len(seg["text"])
        if cur:
            chunks.append({"segments": cur, "chars": cur_len})

        for idx, ch in enumerate(chunks, 1):
            blocks = []
            files_in_chunk = []
            for seg in ch["segments"]:
                label = f"### FILE {seg['path']} ({seg['category']}"
                if seg["parts"] > 1:
                    label += f", part {seg['part']}/{seg['parts']}"
                label += f", {len(seg['text'])} chars)"
                blocks.append(label + "\n" + seg["text"])
                if seg["path"] not in files_in_chunk:
                    files_in_chunk.append(seg["path"])
            chunk_text = "\n".join(blocks)
            cpath = chunk_dir / f"chunk-{idx:02d}.txt"
            atomic_write_text(cpath, chunk_text)
            chunk_meta.append(
                {
                    "index": idx,
                    "files": files_in_chunk,
                    "chars": len(chunk_text),
                    "path": str(cpath),
                }
            )
        brief = {
            "schema": 1,
            "generated_at_utc": fmt_utc(utc_now()),
            "item": item,
            "map_reduce": True,
            "diff_total_chars": total_chars,
            "files": [
                {k: v for k, v in f.items() if k != "diff"} for f in per_file
            ],
            "chunks": chunk_meta,
            "glossary_hits": hits,
            "notes": [
                "大版本：diff 已按行边界无损拆分为若干 chunk 文件（见 chunks[].path）。",
                "请先逐 chunk 阅读并各自摘要（Map），再合并为单条 sub-update JSON（Reduce）。",
                "数值/字段/内部名必须来自 chunk 或 glossary_hits；translated=false 的术语保留英文原文并标注暂无国服译名。",
            ],
        }
        atomic_write_json(dirs["bundles"] / item["filename"], brief)
        return brief

    bundle = {
        "schema": 1,
        "generated_at_utc": fmt_utc(utc_now()),
        "item": item,
        "map_reduce": False,
        "diff_total_chars": total_chars,
        "files": per_file,
        "chunks": [],
        "glossary_hits": hits,
        "notes": [
            "数值/字段/内部名必须来自本 bundle 或 glossary_hits；术语译名以 glossary_hits 为准。",
            "translated=false 的术语保留英文原文并标注暂无国服译名。",
        ],
    }
    atomic_write_json(dirs["bundles"] / item["filename"], bundle)
    return bundle


def make_trivial_payload(item: dict, files: list[dict], reason_files: list[str]) -> dict:
    now = fmt_utc(utc_now())
    return {
        "update_id": item["update_id"],
        "short_sha": item["last_short_sha"],
        "commit_time_utc": item["commit_time_utc"],
        "processed_time_utc": now,
        "importance": "trivial",
        "headline": "仅构建清单或引擎诊断字符串变化，英文源无玩法或本地化文本变更。",
        "commits": item["commits"],
        "sections": [],
        "sources": {
            "files": [f["path"] for f in files],
            "truncated": False,
            "map_reduce": False,
            "deterministic": True,
            "note": "所有变更均位于白名单之外（manifests/清单/引擎诊断字符串等）",
            "noise_files": reason_files,
        },
    }


# ---------------------------------------------------------------------------
# Upstream check / fetch
# ---------------------------------------------------------------------------

def upstream_ls_remote(cfg: dict, repo: Path) -> str:
    remote = cfg.get("upstream_remote", "origin")
    branch = cfg.get("upstream_branch", "master")
    proc = run_git(["ls-remote", remote, f"refs/heads/{branch}"], repo, cfg, timeout=45)
    if proc.returncode != 0:
        raise RuntimeError(f"ls-remote failed: {proc.stderr.strip()[:300]}")
    line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    if not line:
        raise RuntimeError("ls-remote returned no refs")
    return line.split()[0]


def upstream_fetch(cfg: dict, repo: Path) -> None:
    remote = cfg.get("upstream_remote", "origin")
    branch = cfg.get("upstream_branch", "master")
    proc = run_git(["fetch", "--prune", remote, branch], repo, cfg, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"upstream fetch failed: {proc.stderr.strip()[:400]}")


def unpushed_count(cfg: dict) -> int:
    has_upstream = run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], SITE_ROOT, cfg)
    if has_upstream.returncode != 0:
        # No upstream configured (e.g. first ever run): count commits not on any remote.
        proc = run_git(["rev-list", "--count", "HEAD", "--not", "--remotes"], SITE_ROOT, cfg)
        return int(proc.stdout.strip() or 0) if proc.returncode == 0 else 0
    proc = run_git(["rev-list", "--count", "@{u}..HEAD"], SITE_ROOT, cfg, check=True)
    return int(proc.stdout.strip() or 0)


def trigger_push_retry(cfg: dict) -> tuple[bool, str]:
    script = SCRIPT_DIR / "build_publish.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--push-only"],
        cwd=str(SITE_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()[-1500:]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    started = time.time()
    cfg = load_config()
    baseline_override = None
    if "--baseline-sha" in argv:
        baseline_override = argv[argv.index("--baseline-sha") + 1]
    status = "ERROR"
    error = None
    versions_out: list[str] = []
    model_count = 0
    pushed_flag: bool | None = None

    def finish(code: int, payload: dict) -> int:
        nonlocal status, error
        status = payload.get("status", status)
        error = payload.get("error") or error
        atomic_write_json(dirs["work"] / "queue.json", payload)
        append_heartbeat(
            cfg,
            "extract",
            started,
            status,
            versions=versions_out,
            pushed=pushed_flag,
            model_required=model_count,
            error=error,
            extra={"queue": str(dirs["work"] / "queue.json")},
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code

    dirs = work_dirs(cfg)
    try:
        # ---- 0. credentials/config preflight (non-fatal here) -----------------
        # ---- 1. unpushed local commits check (BEFORE upstream) ----------------
        try:
            unpushed = unpushed_count(cfg)
        except Exception as exc:  # noqa: BLE001
            return finish(2, {"status": "ERROR", "error": f"unpushed check failed: {exc}"})

        pushed_this_run = False
        if unpushed > 0:
            ok, msg = trigger_push_retry(cfg)
            pushed_flag = ok
            if not ok:
                return finish(
                    2,
                    {
                        "status": "PUSH_FAILED",
                        "error": "unpushed local commits exist and push retry failed",
                        "unpushed_commits": unpushed,
                        "push_output": msg,
                    },
                )
            pushed_this_run = True

        upstream_repo = resolve_path(cfg["upstream_path"])
        if not (upstream_repo / ".git").exists():
            return finish(2, {"status": "ERROR", "error": f"upstream mirror missing: {upstream_repo}"})

        state = load_state(baseline_override)
        last_sha = state.get("last_processed_sha")
        if not last_sha:
            return finish(2, {"status": "ERROR", "error": "state.last_processed_sha is not set"})

        # ---- 2. cheap upstream check -----------------------------------------
        remote_head = upstream_ls_remote(cfg, upstream_repo)
        head_sha = remote_head
        rev: list[str] = []
        if remote_head != last_sha:
            # ---- 3. fetch and validate range ---------------------------------
            upstream_fetch(cfg, upstream_repo)
            branch = cfg.get("upstream_branch", "master")
            remote_ref = f"refs/remotes/{cfg.get('upstream_remote', 'origin')}/{branch}"
            head_sha = run_git(["rev-parse", remote_ref], upstream_repo, cfg, check=True).stdout.strip()
            if run_git(["cat-file", "-e", f"{last_sha}^{{commit}}"], upstream_repo, cfg).returncode != 0:
                return finish(
                    2,
                    {
                        "status": "STATE_ERROR",
                        "error": f"last_processed_sha {last_sha} not present in shallow upstream clone",
                    },
                )
            anc = run_git(["merge-base", "--is-ancestor", last_sha, head_sha], upstream_repo, cfg)
            if anc.returncode != 0:
                return finish(
                    2,
                    {
                        "status": "STATE_ERROR",
                        "error": f"last_processed_sha {last_sha} is not an ancestor of {head_sha}",
                    },
                )
            rev = run_git(
                ["rev-list", "--reverse", f"{last_sha}..{head_sha}"], upstream_repo, cfg, check=True
            ).stdout.split()

        # ---- 4. group consecutive commits by ClientVersion -------------------
        groups: list[dict] = []
        prev_version = state.get("last_version")
        for sha in rev:
            info = commit_info(upstream_repo, sha, cfg)
            ver = client_version_at(upstream_repo, sha, cfg) or prev_version
            if ver is None:
                return finish(2, {"status": "ERROR", "error": f"cannot determine ClientVersion for {sha}"})
            prev_version = ver
            if groups and groups[-1]["version"] == ver:
                groups[-1]["commits"].append(info)
                groups[-1]["last_sha"] = sha
                groups[-1]["last_short_sha"] = info["short_sha"]
                groups[-1]["commit_time_utc"] = info["commit_time_utc"]
            else:
                groups.append(
                    {
                        "version": ver,
                        "commits": [info],
                        "first_sha": sha,
                        "last_sha": sha,
                        "last_short_sha": info["short_sha"],
                        "commit_time_utc": info["commit_time_utc"],
                    }
                )

        # ---- 5. build queue with cap -----------------------------------------
        clear_work_items(cfg, dirs)
        patches = existing_patches()
        latest_file = latest_patch_filename(patches, state)
        glossary = load_glossary(cfg)
        max_nontrivial = int(cfg.get("max_nontrivial_per_run", 3))
        items: list[dict] = []
        planned: dict[str, str] = {}
        base = last_sha
        nontrivial_seen = 0
        deferred = 0
        for idx, grp in enumerate(groups):
            files = changed_files(upstream_repo, base, grp["last_sha"], cfg)
            wl_files = [
                {"path": f["path"], "status": f["status"]}
                for f in files
                if classify_path(f["path"])
            ]
            trivial = len(wl_files) == 0
            if not trivial and nontrivial_seen >= max_nontrivial:
                deferred = len(groups) - idx
                break
            filename, mode = next_filename(grp["version"], patches, latest_file, planned)
            planned[grp["version"]] = filename
            update_id = f"{grp['version']}-{grp['last_short_sha']}"
            item = {
                "index": len(items),
                "version": grp["version"],
                "filename": filename,
                "mode": mode,
                "update_id": update_id,
                "commits": [c["short_sha"] for c in grp["commits"]],
                "commit_shas": [c["sha"] for c in grp["commits"]],
                "commit_time_utc": grp["commit_time_utc"],
                "last_sha": grp["last_sha"],
                "last_short_sha": grp["last_short_sha"],
                "base_sha": base,
                "importance_hint": "trivial" if trivial else "nontrivial",
                "model_required": not trivial,
                "wl_files": wl_files,
                "noise_files": [f["path"] for f in files if not classify_path(f["path"])],
            }
            additions, deletions = diff_stat(
                upstream_repo, base, grp["last_sha"], [f["path"] for f in wl_files], cfg
            )
            item["stats"] = {
                "files_total": len(files),
                "files_whitelisted": len(wl_files),
                "additions": additions,
                "deletions": deletions,
            }
            if mode == "append":
                existing = patches.get(filename, {})
                item["existing_update_ids"] = existing.get("update_ids") or []
                if update_id in item["existing_update_ids"]:
                    item["already_present"] = True
            if trivial:
                payload = make_trivial_payload(item, files, [f["path"] for f in files])
                tpath = dirs["trivial"] / filename
                atomic_write_json(tpath, payload)
                item["trivial_payload_path"] = str(tpath)
                item["payload_path"] = str(tpath)
            else:
                nontrivial_seen += 1
                item["payload_path"] = str(dirs["payloads"] / filename)
                item["expected_payload_schema"] = "sub-update (single object, see bundle notes)"
                bundle = build_bundle(cfg, upstream_repo, item, base, grp["last_sha"], glossary, dirs)
                item["bundle_path"] = str(dirs["bundles"] / filename)
                item["map_reduce"] = bool(bundle.get("map_reduce"))
                item["diff_chars"] = bundle.get("diff_total_chars", 0)
                if bundle.get("map_reduce"):
                    item["chunk_files"] = [c["path"] for c in bundle.get("chunks", [])]
                item["glossary_hits"] = len(bundle.get("glossary_hits", []))
            items.append(item)
            versions_out.append(grp["version"])
            base = grp["last_sha"]
        model_count = nontrivial_seen

        # ---- 6. official Simplified Chinese localization source --------------
        # Deterministic (no model): diffs only *_schinese.txt files from the
        # mirror repo and enqueues ready-to-accept payloads. Independent state
        # pointer: state.zh_source.last_processed_sha.
        zh_cfg = cfg.get("zh_source") or {}
        zh_report: dict = {"enabled": bool(zh_cfg.get("enabled", True))}
        zh_error = None
        if zh_cfg.get("enabled", True):
            zh_repo = zh_cfg.get("repo") or zh_source.DEFAULT_REPO
            zh_branch = zh_cfg.get("branch") or zh_source.DEFAULT_BRANCH
            zh_state = state.get("zh_source") or {}
            zh_last = zh_state.get("last_processed_sha")
            zh_report.update({"repo": zh_repo, "last_processed_sha": zh_last})
            try:
                if not zh_last:
                    raise zh_source.ZhSourceError("state.zh_source.last_processed_sha is not set")
                new_zh = zh_source.commits_since(zh_repo, zh_branch, zh_last)
                zh_report["new_commits"] = len(new_zh)
                max_zh = int(zh_cfg.get("max_commits_per_run", 3))
                zh_used = new_zh[:max_zh]
                zh_report["deferred"] = max(0, len(new_zh) - len(zh_used))
                for zc in zh_used:
                    zsha = zc["sha"]
                    zshort = zsha[:8]
                    collected = zh_source.collect_commit_changes(zh_repo, zsha)
                    detail = collected["detail"]
                    version = zh_source.version_at_commit(zh_repo, zsha, detail.get("message", ""))
                    commit_time = fmt_utc(parse_utc(detail["date"]))
                    payload_zh = zh_source.build_zh_payload(
                        version,
                        zsha,
                        commit_time,
                        fmt_utc(utc_now()),
                        collected["pairs"],
                        repo=zh_repo,
                    )
                    targets = collected["targets"]
                    has_content = bool(payload_zh.get("sections"))
                    stats = {
                        "files_total": len(detail.get("files") or []),
                        "files_schinese": len(targets),
                        "files_whitelisted": len(targets),
                        "additions": sum(t.get("additions", 0) for t in targets),
                        "deletions": sum(t.get("deletions", 0) for t in targets),
                    }
                    if not has_content:
                        # Commit has no schinese token changes (other languages /
                        # binaries / formatting only): advance the zh pointer
                        # without publishing a patch update.
                        zitem = {
                            "index": len(items),
                            "source": "zh_localization",
                            "source_repo": zh_repo,
                            "version": version,
                            "filename": None,
                            "mode": "pointer",
                            "update_id": None,
                            "commits": [zshort],
                            "commit_shas": [zsha],
                            "commit_time_utc": commit_time,
                            "last_sha": zsha,
                            "last_short_sha": zshort,
                            "importance_hint": "pointer-only",
                            "model_required": False,
                            "deterministic_kind": "zh_pointer",
                            "pointer_only": True,
                            "wl_files": [
                                {"path": t["path"], "status": t.get("status") or "M"} for t in targets
                            ],
                            "noise_files": [],
                            "stats": stats,
                        }
                        items.append(zitem)
                        continue
                    filename, mode = next_filename(version, patches, latest_file, planned)
                    planned[version] = filename
                    update_id = payload_zh["update_id"]
                    zitem = {
                        "index": len(items),
                        "source": "zh_localization",
                        "source_repo": zh_repo,
                        "version": version,
                        "filename": filename,
                        "mode": mode,
                        "update_id": update_id,
                        "commits": [zshort],
                        "commit_shas": [zsha],
                        "commit_time_utc": commit_time,
                        "last_sha": zsha,
                        "last_short_sha": zshort,
                        "importance_hint": payload_zh["importance"],
                        "model_required": False,
                        "deterministic_kind": "zh_localization",
                        "wl_files": [
                            {"path": t["path"], "status": t.get("status") or "M"} for t in targets
                        ],
                        "noise_files": [],
                        "stats": stats,
                    }
                    if mode == "append":
                        existing = patches.get(filename, {})
                        zitem["existing_update_ids"] = existing.get("update_ids") or []
                        if update_id in zitem["existing_update_ids"]:
                            zitem["already_present"] = True
                    ppath = dirs["zh"] / f"{version}-{zshort}.json"
                    atomic_write_json(ppath, payload_zh)
                    zitem["payload_path"] = str(ppath)
                    items.append(zitem)
                    if version not in versions_out:
                        versions_out.append(version)
                zh_report.update(
                    {
                        "status": "OK",
                        "items": len(zh_used),
                        "pointer_only": sum(1 for it in items if it.get("pointer_only")),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                zh_error = f"{type(exc).__name__}: {exc}"
                zh_report.update({"status": "ERROR", "error": zh_error})

        # ---- 7. persist queue -------------------------------------------------
        generated_at = fmt_utc(utc_now())
        if not items:
            if zh_error and not rev:
                payload = {
                    "status": "ERROR",
                    "error": f"zh source failed: {zh_error}",
                    "zh_source": zh_report,
                    "last_processed_sha": last_sha,
                    "upstream_head": head_sha,
                    "items": [],
                }
                return finish(2, payload)
            payload = {
                "status": "PUSH_RETRY_OK" if pushed_this_run else "NO_UPDATES",
                "pushed": pushed_this_run,
                "last_processed_sha": last_sha,
                "upstream_head": head_sha,
                "items": [],
                "zh_source": zh_report,
            }
            return finish(0, payload)

        payload = {
            "status": "OK",
            "generated_at_utc": generated_at,
            "pushed": pushed_this_run,
            "last_processed_sha": last_sha,
            "upstream_head": head_sha,
            "new_commits": len(rev),
            "zh_source": zh_report,
            "items": items,
            "deferred": {
                "groups": deferred,
                "note": "non-trivial per-run cap reached; remaining versions stay for the next run"
                if deferred
                else "",
            },
            "limits": {"max_nontrivial_per_run": max_nontrivial},
            "paths": {
                "queue": str(dirs["work"] / "queue.json"),
                "payloads": str(dirs["payloads"]),
                "trivial": str(dirs["trivial"]),
                "zh": str(dirs["zh"]),
                "bundles": str(dirs["bundles"]),
            },
        }
        return finish(0, payload)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        try:
            return finish(2, {"status": "ERROR", "error": error})
        except Exception:
            print(f"extract failed: {error}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
