#!/usr/bin/env python3
"""Official Simplified Chinese localization source (muk-as/DOTA2_CLIENT).

Scope is deliberately limited to ``*_schinese.txt`` files under the client's
``resource/`` trees (pak01_dir localization, novels, addons). For every new
commit of the mirror repo we fetch only the changed schinese files (old + new
raw text, no repo clone), run a deterministic token-level diff and produce a
ready-to-accept sub-update payload (category ``zh_localization``).

No model is involved: translation strings are facts, so they are never
rewritten or summarized by an LLM. If a schinese file only had formatting /
comment edits, a trivial payload is produced so the source pointer can still
advance.
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REPO = "muk-as/DOTA2_CLIENT"
DEFAULT_BRANCH = "master"
API_BASE = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"
USER_AGENT = "dota2-updates-zh-source/1.0"

SS_RE = re.compile(r'^\s*"((?:[^"\\]|\\.)+)"\s+"((?:[^"\\]|\\.)*)"\s*$', re.M)
SERIES_RE = re.compile(r"^(.*)_(\d+)$")
VERSION_SUBJECT_RE = re.compile(r"^\s*(\d{4,})\b")

CATEGORY = "zh_localization"

FILE_LABELS = {
    "dark_carnival_game_mode": "暗黑嘉年华模式",
    "dota": "客户端通用文本",
    "abilities": "技能文本",
    "items": "物品文本",
    "hero_lore": "英雄背景故事",
    "tips": "小贴士",
    "chat": "聊天文本",
    "richpresence": "状态文本",
    "patchnotes": "更新日志",
    "darkcarnival": "暗黑嘉年华小说",
    "quartero": "活动文本",
    "monsterhunter": "怪物猎人联动文本",
    "crownfall": "倾天之战文本",
}
ADDON_LABELS = {
    "dark_carnival": "暗黑嘉年华附加内容",
    "hero_demo": "英雄演示附加内容",
}


class ZhSourceError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------

def _request_headers(url: str) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(API_BASE):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_get_bytes(url: str, timeout: int = 30, retries: int = 3) -> bytes:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=_request_headers(url))
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise FileNotFoundError(url) from exc
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            if exc.code in (403, 429) and "rate limit" in detail.lower():
                raise ZhSourceError(f"GitHub API rate limited on {url}: {detail}") from exc
            if exc.code < 500:
                raise ZhSourceError(f"GET {url} -> HTTP {exc.code}: {detail}") from exc
            last = exc
        except Exception as exc:  # noqa: BLE001
            last = exc
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1))
    raise ZhSourceError(f"GET {url} failed: {last}")


def api_get_json(url: str) -> object:
    return json.loads(http_get_bytes(url).decode("utf-8"))


def raw_file(repo: str, sha: str, path: str) -> str | None:
    """Return UTF-8 text of path at sha, or None when the file does not exist."""
    quoted = urllib.parse.quote(path, safe="/")
    url = f"{RAW_BASE}/{repo}/{sha}/{quoted}"
    try:
        raw = http_get_bytes(url, timeout=45)
    except FileNotFoundError:
        return None
    return raw.decode("utf-8-sig", "replace")


# ---------------------------------------------------------------------------
# Git mirror metadata (GitHub REST API)
# ---------------------------------------------------------------------------

def commits_since(
    repo: str, branch: str, baseline_sha: str, per_page: int = 50, max_pages: int = 3
) -> list[dict]:
    """Return commits newer than baseline_sha in chronological order."""
    seen: list[dict] = []
    for page in range(1, max_pages + 1):
        url = (
            f"{API_BASE}/repos/{repo}/commits?sha={urllib.parse.quote(branch)}"
            f"&per_page={per_page}&page={page}"
        )
        data = api_get_json(url)
        if not isinstance(data, list) or not data:
            break
        for c in data:
            sha = c.get("sha")
            if sha == baseline_sha:
                return list(reversed(seen))
            commit = c.get("commit") or {}
            seen.append(
                {
                    "sha": sha,
                    "message": (commit.get("message") or "").splitlines()[0][:160],
                    "date": (commit.get("committer") or {}).get("date")
                    or (commit.get("author") or {}).get("date"),
                }
            )
        if len(data) < per_page:
            break
    raise ZhSourceError(
        f"baseline {baseline_sha[:12]} not found in last {max_pages * per_page} commits of {repo}@{branch}"
    )


def commit_detail(repo: str, sha: str) -> dict:
    data = api_get_json(f"{API_BASE}/repos/{repo}/commits/{sha}")
    if not isinstance(data, dict):
        raise ZhSourceError(f"unexpected commit payload for {repo}@{sha}")
    commit = data.get("commit") or {}
    files = [
        {
            "path": f.get("filename"),
            "status": f.get("status"),
            "additions": f.get("additions", 0),
            "deletions": f.get("deletions", 0),
        }
        for f in data.get("files") or []
        if f.get("filename")
    ]
    return {
        "sha": data.get("sha") or sha,
        "date": (commit.get("committer") or {}).get("date")
        or (commit.get("author") or {}).get("date"),
        "message": commit.get("message") or "",
        "parents": [p.get("sha") for p in data.get("parents") or [] if p.get("sha")],
        "files": files,
    }


def is_schinese_loc_path(path: str) -> bool:
    """Only Simplified Chinese client localization files under resource/ trees."""
    if not path.endswith("_schinese.txt"):
        return False
    if path.startswith("game/dota/pak01_dir/resource/"):
        return True
    if path.startswith("game/dota_addons/") and "/resource/" in path:
        return True
    return False


def version_at_commit(repo: str, sha: str, subject: str = "") -> str:
    """ClientVersion from raw steam.inf at sha, falling back to commit subject."""
    try:
        text = raw_file(repo, sha, "game/dota/steam.inf")
    except ZhSourceError:
        text = None
    if text:
        for line in text.splitlines():
            if line.startswith("ClientVersion="):
                ver = line.split("=", 1)[1].strip()
                if ver:
                    return ver
    m = VERSION_SUBJECT_RE.match(subject or "")
    if m:
        return m.group(1)
    raise ZhSourceError(f"cannot determine ClientVersion for {repo}@{sha[:12]}")


# ---------------------------------------------------------------------------
# Token parsing / diff / payload (pure, deterministic)
# ---------------------------------------------------------------------------

def _unescape_kv(s: str) -> str:
    return s.replace('\\"', '"').replace("\\\\", "\\")


def parse_loc_tokens(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in SS_RE.finditer(text or ""):
        out[_unescape_kv(m.group(1))] = _unescape_kv(m.group(2))
    return out


def diff_tokens(old: dict[str, str], new: dict[str, str]) -> dict:
    added = [(k, v) for k, v in new.items() if k not in old]
    changed = [(k, old[k], v) for k, v in new.items() if k in old and old[k] != v]
    removed = [(k, v) for k, v in old.items() if k not in new]
    return {"added": added, "changed": changed, "removed": removed}


def clean_text(value: str, limit: int = 900) -> str:
    s = html.unescape(str(value))
    s = re.sub(r"(?i)<br\s*/?>", " ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def pair_text(old: str, new: str, limit: int = 950) -> str:
    o, n = clean_text(old, limit), clean_text(new, limit)
    if len(o) + len(n) + 3 <= limit:
        return f"{o} → {n}"
    half = max(40, (limit - 3) // 2)
    return f"{clean_text(o, half)} → {clean_text(n, half)}"


def file_label(path: str) -> str:
    if "/dota_addons/" in path:
        addon = path.split("/dota_addons/", 1)[1].split("/", 1)[0]
        return ADDON_LABELS.get(addon, f"{addon} 附加内容")
    base = os.path.basename(path)
    stem = base[: -len("_schinese.txt")] if base.endswith("_schinese.txt") else base
    if "/localization/novels/" in path:
        return FILE_LABELS.get(stem, f"小说 · {stem.replace('_', ' ')}")
    return FILE_LABELS.get(stem, stem.replace("_", " "))


def clip_row(text: str) -> str:
    text = text.strip() or "（空文本）"
    return text if len(text) <= 1000 else text[:999].rstrip() + "…"


def _diff_row_text(kind: str, old: str | None, new: str | None) -> str:
    if kind == "added":
        return clean_text(new or "")
    if kind == "changed":
        return pair_text(old or "", new or "")
    return clean_text(old or "") + "（已移除）"


def _file_entries(path: str, old_tokens: dict[str, str], new_tokens: dict[str, str], diff: dict) -> tuple[list[dict], int, int, int]:
    """Group one file's token diff into readable entries.

    * Numbered series (``<prefix>_1 .. <prefix>_N``, plus optional ``<prefix>_Header``)
      become one entry (e.g. in-game recent-changes notes), rendered folded in
      the template when long.
    * Everything else becomes one "译名新增与修订" entry per file.
    """
    label = file_label(path)
    diff_map: dict[str, tuple[str, str | None, str | None]] = {}
    order: list[str] = []
    for k, v in diff["added"]:
        diff_map[k] = ("added", None, v)
        order.append(k)
    for k, o, v in diff["changed"]:
        diff_map[k] = ("changed", o, v)
        order.append(k)
    for k, v in diff["removed"]:
        diff_map[k] = ("removed", v, None)
        order.append(k)

    numeric: dict[str, list[str]] = {}
    for k in order:
        m = SERIES_RE.match(k)
        if m:
            numeric.setdefault(m.group(1), []).append(k)
    series_prefixes = {p for p, keys in numeric.items() if len(keys) >= 2}

    groups: dict[str, dict] = {}
    series_keys: set[str] = set()
    for k in order:
        m = SERIES_RE.match(k)
        if m and m.group(1) in series_prefixes:
            groups.setdefault(m.group(1), {"rows": [], "header_key": None})["rows"].append((int(m.group(2)), k))
            series_keys.add(k)
        elif k.endswith("_Header") and k[: -len("_Header")] in series_prefixes:
            groups.setdefault(k[: -len("_Header")], {"rows": [], "header_key": None})["header_key"] = k
            series_keys.add(k)

    entries: list[dict] = []

    single_changes: list[dict] = []
    for k in order:
        if k in series_keys:
            continue
        kind, a, b = diff_map[k]
        field = {"added": "新增", "changed": "修订", "removed": "移除"}[kind]
        single_changes.append(
            {"field": field, "text": clip_row(_diff_row_text(kind, a, b)), "translated": True}
        )
    single_changes.sort(key=lambda c: {"新增": 0, "修订": 1, "移除": 2}.get(c["field"], 9))
    if single_changes:
        entries.append(
            {
                "title": f"{label} · 译名新增与修订"[:200],
                "internal_name": os.path.basename(path)[:200],
                "changes": single_changes,
            }
        )

    for prefix in sorted(groups):
        info = groups[prefix]
        rows = sorted(info["rows"], key=lambda r: r[0])
        header_key = info.get("header_key")
        header_val = clean_text(new_tokens.get(header_key, "")) if header_key else ""
        if not header_val:
            header_val = clean_text(new_tokens.get(prefix + "_Header", ""))
        title_kind = "更新说明" if "recentchanges" in prefix.lower() else prefix
        title = f"{label} · {title_kind}"
        if header_val:
            title += f"（{header_val}）"
        changes = []
        for _idx, key in rows:
            kind, a, b = diff_map[key]
            changes.append(
                {"field": "", "text": clip_row(_diff_row_text(kind, a, b)), "translated": True}
            )
        entries.append(
            {"title": title[:200], "internal_name": prefix[:200], "changes": changes}
        )

    return entries, len(diff["added"]), len(diff["changed"]), len(diff["removed"])


def build_zh_payload(
    version: str,
    sha: str,
    commit_time_utc: str,
    processed_time_utc: str,
    file_pairs: list[dict],
    repo: str = DEFAULT_REPO,
) -> dict:
    """Build a deterministic sub-update payload from changed schinese files.

    file_pairs: [{"path": str, "old": str, "new": str}, ...]
    """
    short_sha = sha[:8]
    update_id = f"{version}-{short_sha}"
    all_entries: list[dict] = []
    total_added = total_changed = total_removed = 0
    labels: list[str] = []
    paths: list[str] = []

    for fp in sorted(file_pairs, key=lambda f: f["path"]):
        path = fp["path"]
        paths.append(path)
        old_tokens = parse_loc_tokens(fp.get("old") or "")
        new_tokens = parse_loc_tokens(fp.get("new") or "")
        diff = diff_tokens(old_tokens, new_tokens)
        if not any(diff.values()):
            continue
        entries, a, c, r = _file_entries(path, old_tokens, new_tokens, diff)
        total_added += a
        total_changed += c
        total_removed += r
        for e in entries:
            all_entries.append(e)
        lab = file_label(path)
        if lab not in labels:
            labels.append(lab)

    sources = {
        "files": paths,
        "truncated": False,
        "map_reduce": False,
        "deterministic": True,
        "source": repo,
        "commit": sha,
        "scope": "schinese-only",
        "note": "官方简体中文本地化文件 token 级 diff（仅 *_schinese.txt）",
    }

    if not all_entries:
        return {
            "update_id": update_id,
            "short_sha": short_sha,
            "commit_time_utc": commit_time_utc,
            "processed_time_utc": processed_time_utc,
            "importance": "trivial",
            "headline": "官方简体中文本地化文件仅有格式或注释调整，无译文变更。",
            "commits": [short_sha],
            "sections": [],
            "sources": sources,
            "source": repo,
        }

    parts = []
    if total_added:
        parts.append(f"新增 {total_added} 条")
    if total_changed:
        parts.append(f"修订 {total_changed} 条")
    if total_removed:
        parts.append(f"移除 {total_removed} 条")
    label_text = "、".join(labels[:2]) + ("等" if len(labels) > 2 else "")
    headline = f"官方简体中文翻译更新：{'、'.join(parts)}（{label_text}）。"
    if len(headline) > 240:
        headline = headline[:239] + "…"

    return {
        "update_id": update_id,
        "short_sha": short_sha,
        "commit_time_utc": commit_time_utc,
        "processed_time_utc": processed_time_utc,
        "importance": "minor",
        "headline": headline,
        "commits": [short_sha],
        "sections": [{"category": CATEGORY, "entries": all_entries}],
        "sources": sources,
        "source": repo,
    }


def collect_commit_changes(repo: str, sha: str) -> dict:
    """Fetch commit metadata + changed schinese file contents (old/new)."""
    detail = commit_detail(repo, sha)
    parent = detail["parents"][0] if detail["parents"] else None
    targets = [f for f in detail["files"] if is_schinese_loc_path(f["path"])]
    pairs: list[dict] = []
    for f in targets:
        path = f["path"]
        new_text = raw_file(repo, sha, path) or ""
        old_text = raw_file(repo, parent, path) if parent else ""
        pairs.append({"path": path, "old": old_text or "", "new": new_text, "status": f.get("status")})
    return {"detail": detail, "parent": parent, "targets": targets, "pairs": pairs}
