#!/usr/bin/env python3
"""Validate, compile and publish Dota 2 update patch records.

Commands
--------
  build_publish.py --validate
  build_publish.py --rebuild
  build_publish.py --accept <queue_item_index>
  build_publish.py --push-only

Design notes
------------
* Validation + full static compilation happen BEFORE state.json is advanced.
* Each --accept commits and pushes immediately (per-version persistence).
* If push fails the local commit is kept; the next run's extract.py detects
  unpushed commits and triggers --push-only.
* state.json is tracked in git; docs/ is fully recompiled from data/patches/.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import time
from datetime import timezone
from email.utils import format_datetime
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
    utc_now_iso,
)

from jinja2 import Environment, FileSystemLoader, select_autoescape  # noqa: E402
from markupsafe import Markup, escape  # noqa: E402
import icons  # noqa: E402

TEMPLATES_DIR = SITE_ROOT / "templates"
STATIC_DIR = SITE_ROOT / "static"
DATA_DIR = SITE_ROOT / "data"
PATCHES_DIR = DATA_DIR / "patches"
DOCS_DIR = SITE_ROOT / "docs"
STATE_PATH = DATA_DIR / "state.json"
QUEUE_PATH = resolve_path(load_config()["work_dir"]) / "queue.json"
REPORTS_DIR = resolve_path(load_config()["logs_dir"])

ALLOWED_IMPORTANCE = {"major", "minor", "trivial"}
ALLOWED_CATEGORIES = {"heroes", "items", "abilities", "gameplay", "ui", "localization", "zh_localization", "other"}
HEX_RE = re.compile(r"^[0-9a-f]{7,40}$")
ID_RE = re.compile(r"^[0-9A-Za-z._-]+$")
VERSION_RE = re.compile(r"^\d+[0-9A-Za-z._-]*$")
SOURCE_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

IMPORTANCE_LABELS = {"major": "重要", "minor": "一般", "trivial": "trivial · 仅清单"}
CATEGORY_LABELS = {
    "heroes": "英雄",
    "items": "物品",
    "abilities": "技能",
    "gameplay": "玩法与平衡",
    "ui": "界面",
    "localization": "本地化文本",
    "zh_localization": "官方简中翻译",
    "other": "其他",
}


class ValidationError(RuntimeError):
    pass


class PushError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _need_str(obj: dict, key: str, where: str, *, allow_empty: bool = False, max_len: int | None = None) -> str:
    val = obj.get(key)
    if not isinstance(val, str):
        raise ValidationError(f"{where}.{key}: must be a string")
    if not allow_empty and not val.strip():
        raise ValidationError(f"{where}.{key}: must not be empty")
    if max_len and len(val) > max_len:
        raise ValidationError(f"{where}.{key}: too long ({len(val)} > {max_len})")
    return val


def _need_utc(obj: dict, key: str, where: str) -> str:
    val = _need_str(obj, key, where)
    try:
        dt = parse_utc(val)
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(f"{where}.{key}: invalid UTC timestamp {val!r} ({exc})") from exc
    if not re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", val):
        raise ValidationError(f"{where}.{key}: expected format YYYY-MM-DDTHH:MM:SSZ, got {val!r}")
    return val


def validate_subupdate(u: object, where: str = "update") -> None:
    if not isinstance(u, dict):
        raise ValidationError(f"{where}: must be an object")
    uid = _need_str(u, "update_id", where, max_len=80)
    if not ID_RE.match(uid):
        raise ValidationError(f"{where}.update_id: invalid characters")
    sha = _need_str(u, "short_sha", where)
    if not HEX_RE.match(sha):
        raise ValidationError(f"{where}.short_sha: must be 7-40 lowercase hex chars")
    _need_utc(u, "commit_time_utc", where)
    _need_utc(u, "processed_time_utc", where)
    imp = _need_str(u, "importance", where)
    if imp not in ALLOWED_IMPORTANCE:
        raise ValidationError(f"{where}.importance: must be one of {sorted(ALLOWED_IMPORTANCE)}")
    if "source" in u and u["source"] is not None:
        if not isinstance(u["source"], str) or not SOURCE_RE.match(u["source"]):
            raise ValidationError(f"{where}.source: must match owner/repo")
    _need_str(u, "headline", where, max_len=240)
    commits = u.get("commits")
    if not isinstance(commits, list) or not commits:
        raise ValidationError(f"{where}.commits: must be a non-empty array")
    for c in commits:
        if not isinstance(c, str) or not HEX_RE.match(c):
            raise ValidationError(f"{where}.commits: invalid commit hash {c!r}")
    sections = u.get("sections")
    if not isinstance(sections, list):
        raise ValidationError(f"{where}.sections: must be an array")
    if imp != "trivial" and not sections:
        raise ValidationError(f"{where}.sections: non-trivial updates require at least one section")
    for si, sec in enumerate(sections):
        sw = f"{where}.sections[{si}]"
        if not isinstance(sec, dict):
            raise ValidationError(f"{sw}: must be an object")
        cat = _need_str(sec, "category", sw)
        if cat not in ALLOWED_CATEGORIES:
            raise ValidationError(f"{sw}.category: must be one of {sorted(ALLOWED_CATEGORIES)}")
        entries = sec.get("entries")
        if not isinstance(entries, list) or not entries:
            raise ValidationError(f"{sw}.entries: must be a non-empty array")
        for ei, ent in enumerate(entries):
            ew = f"{sw}.entries[{ei}]"
            if not isinstance(ent, dict):
                raise ValidationError(f"{ew}: must be an object")
            _need_str(ent, "title", ew, max_len=200)
            if "internal_name" in ent and ent["internal_name"] is not None:
                if not isinstance(ent["internal_name"], str) or len(ent["internal_name"]) > 200:
                    raise ValidationError(f"{ew}.internal_name: must be a short string or null")
            changes = ent.get("changes")
            if not isinstance(changes, list) or not changes:
                raise ValidationError(f"{ew}.changes: must be a non-empty array")
            for ci, ch in enumerate(changes):
                cw = f"{ew}.changes[{ci}]"
                if not isinstance(ch, dict):
                    raise ValidationError(f"{cw}: must be an object")
                if not isinstance(ch.get("field", ""), str):
                    raise ValidationError(f"{cw}.field: must be a string")
                _need_str(ch, "text", cw, max_len=1000)
                if not isinstance(ch.get("translated"), bool):
                    raise ValidationError(f"{cw}.translated: must be boolean")
    sources = u.get("sources")
    if sources is not None:
        if not isinstance(sources, dict):
            raise ValidationError(f"{where}.sources: must be an object")
        if "files" in sources and not isinstance(sources["files"], list):
            raise ValidationError(f"{where}.sources.files: must be an array")


def validate_payload_against_item(payload: dict, item: dict) -> None:
    validate_subupdate(payload, "payload")
    checks = [
        ("update_id", payload.get("update_id"), item.get("update_id")),
        ("short_sha", payload.get("short_sha"), item.get("last_short_sha")),
        ("commit_time_utc", payload.get("commit_time_utc"), item.get("commit_time_utc")),
    ]
    for name, got, want in checks:
        if got != want:
            raise ValidationError(f"payload.{name} mismatch: got {got!r}, expected {want!r}")
    want_commits = sorted(item.get("commits") or [])
    got_commits = sorted(payload.get("commits") or [])
    if want_commits != got_commits:
        raise ValidationError(
            f"payload.commits mismatch: got {got_commits!r}, expected {want_commits!r}"
        )


def validate_patch_doc(doc: object, slug: str) -> None:
    where = f"patches/{slug}.json"
    if not isinstance(doc, dict):
        raise ValidationError(f"{where}: root must be an object")
    if doc.get("schema_version") != 1:
        raise ValidationError(f"{where}: schema_version must be 1")
    version = _need_str(doc, "version", where, max_len=20)
    if not VERSION_RE.match(version):
        raise ValidationError(f"{where}.version: invalid version {version!r}")
    if not (slug == version or slug.startswith(version + "-")):
        raise ValidationError(f"{where}: filename must equal version or version-<suffix>")
    updates = doc.get("updates")
    if not isinstance(updates, list) or not updates:
        raise ValidationError(f"{where}.updates: must be a non-empty array")
    seen = set()
    for i, u in enumerate(updates):
        validate_subupdate(u, f"{where}.updates[{i}]")
        if u["update_id"] in seen:
            raise ValidationError(f"{where}: duplicate update_id {u['update_id']}")
        seen.add(u["update_id"])


# ---------------------------------------------------------------------------
# Loading & compiling
# ---------------------------------------------------------------------------

def load_all_patches() -> tuple[dict[str, dict], list[str]]:
    patches: dict[str, dict] = {}
    errors: list[str] = []
    if PATCHES_DIR.exists():
        for p in sorted(PATCHES_DIR.glob("*.json")):
            slug = p.stem
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                validate_patch_doc(doc, slug)
                patches[slug] = doc
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{p.name}: {exc}")
    # global update_id uniqueness
    seen = {}
    for slug, doc in patches.items():
        for u in doc.get("updates", []):
            uid = u.get("update_id")
            if uid in seen:
                errors.append(f"duplicate update_id {uid} in {slug} and {seen[uid]}")
            seen[uid] = slug
    return patches, errors


def _utc_text(ts: str) -> str:
    try:
        return parse_utc(ts).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:  # noqa: BLE001
        return str(ts)


def _rfc822(ts: str) -> str:
    return format_datetime(parse_utc(ts).astimezone(timezone.utc))


def _summary_plain(u: dict) -> str:
    parts = [u.get("headline", "")]
    for sec in u.get("sections", []):
        for ent in sec.get("entries", []):
            bits = [f"[{CATEGORY_LABELS.get(sec.get('category'), sec.get('category'))}] {ent.get('title')}"]
            for ch in ent.get("changes", []):
                txt = ch.get("text", "")
                if not ch.get("translated"):
                    txt += "（暂无国服译名）"
                bits.append(txt)
            parts.append("：".join([bits[0], " ".join(bits[1:])]))
    text = " ".join(parts)
    return text[:900]


# ---------------------------------------------------------------------------
# Rich text rendering for numeric adjustments ("110% → 85%")
# ---------------------------------------------------------------------------

_NUM_SEQ = r"[-+]?\d+(?:\.\d+)?%?(?:\s*[/–—-]\s*[-+]?\d+(?:\.\d+)?%?)*"
_DELTA_RE = re.compile(rf"(?P<old>{_NUM_SEQ})\s*(?P<arrow>→|->|=>)\s*(?P<new>{_NUM_SEQ})")
_REWRITE_RE = re.compile(rf"(?P<lead>改为|变为|调整为|降为|升为)(?P<sp>\s*)(?P<new>{_NUM_SEQ})")
_NUM_TOKEN_RE = re.compile(r"[-+]?\d+(?:\.\d+)?%?")

_DIR_ARROW = {"up": "↑", "down": "↓", "flat": "→", "mixed": "→"}
_DIR_LABEL = {
    "up": "数值上调",
    "down": "数值下调",
    "flat": "数值未变",
    "mixed": "数值有升有降",
}


def _nums(seq: str) -> list[float]:
    return [float(tok.rstrip("%")) for tok in _NUM_TOKEN_RE.findall(seq)]


def _delta_direction(old: str, new: str) -> str:
    """Direction of the numeric move.

    Same-length lists (5/6/7/8 -> 6/7/8/9) are compared position by position;
    different-length lists (100 -> 100/120/140/160) fall back to comparing means.
    """
    o, n = _nums(old), _nums(new)
    if not o or not n:
        return "flat"
    if len(o) == len(n):
        signs = {1 if b - a > 1e-9 else -1 if b - a < -1e-9 else 0 for a, b in zip(o, n)}
        if signs == {1}:
            return "up"
        if signs == {-1}:
            return "down"
        if signs <= {0}:
            return "flat"
        return "mixed"
    om, nm = sum(o) / len(o), sum(n) / len(n)
    if abs(nm - om) < 1e-9:
        return "flat"
    return "up" if nm > om else "down"


def _delta_html(old: str, new: str) -> str:
    d = _delta_direction(old, new)
    return (
        f'<span class="delta delta-{d}" title="{_DIR_LABEL[d]}">'
        f'<span class="delta-old">{escape(old)}</span>'
        f'<span class="delta-arrow" aria-hidden="true">{_DIR_ARROW[d]}</span>'
        f'<span class="delta-new">{escape(new)}</span>'
        f"</span>"
    )


def _rewrite_segment_html(seg: str) -> Markup:
    """Highlight the value in phrases like "改为 50%"."""
    out: list[Markup] = []
    pos = 0
    for m in _REWRITE_RE.finditer(seg):
        out.append(escape(seg[pos:m.start()]))
        out.append(escape(m.group("lead") + m.group("sp")))
        out.append(Markup(f'<span class="new-inline">{escape(m.group("new"))}</span>'))
        pos = m.end()
    out.append(escape(seg[pos:]))
    return Markup("").join(out)


def _rich_text(text: object) -> Markup:
    """Render a change/headline string with vivid numeric deltas.

    "冷却时间 21/20/19/18 → 17/15/13/11 秒" becomes:
    struck-through old value + colored arrow (↑ up / ↓ down) + bold new-value pill.
    Colors only express numeric direction, never buff/nerf.
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    out: list[Markup] = []
    pos = 0
    for m in _DELTA_RE.finditer(text):
        out.append(_rewrite_segment_html(text[pos:m.start()]))
        out.append(Markup(_delta_html(m.group("old"), m.group("new"))))
        pos = m.end()
    out.append(_rewrite_segment_html(text[pos:]))
    return Markup("").join(out)


def _update_has_delta(u: dict) -> bool:
    if isinstance(u.get("headline"), str) and _DELTA_RE.search(u["headline"]):
        return True
    for sec in u.get("sections", []):
        for ent in sec.get("entries", []):
            for ch in ent.get("changes", []):
                if isinstance(ch.get("text"), str) and _DELTA_RE.search(ch["text"]):
                    return True
    return False


def _jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml", "j2"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["importance_label"] = lambda v: IMPORTANCE_LABELS.get(v, v)
    env.filters["category_label"] = lambda v: CATEGORY_LABELS.get(v, v)
    env.filters["utc_text"] = _utc_text
    env.filters["rich"] = _rich_text
    return env


def patch_view_list(patches: dict[str, dict]) -> list[dict]:
    views = []
    for slug, doc in patches.items():
        updates = sorted(doc["updates"], key=lambda u: (u["commit_time_utc"], u["update_id"]), reverse=True)
        latest = updates[0]
        views.append(
            {
                "slug": slug,
                "version": doc["version"],
                "updates": updates,
                "latest": latest,
                "importance": latest["importance"],
            }
        )
    views.sort(key=lambda v: (v["latest"]["commit_time_utc"], v["version"], v["slug"]), reverse=True)
    return views


def _icon_resolver(cfg: dict):
    """Build the Jinja global entry_icon(category, internal_name) -> dict|None."""
    alias_path = resolve_path(cfg.get("texture_alias_path", icons.DEFAULT_ALIAS_RELPATH))
    aliases = icons.load_aliases(alias_path)
    cdn_base = cfg.get("icon_cdn_base") or icons.DEFAULT_CDN_BASE
    return lambda category, internal_name: icons.resolve_icon(
        category, internal_name, aliases, cdn_base
    )


def compile_site(patches: dict[str, dict], cfg: dict, now_iso: str | None = None) -> dict[str, str]:
    """Render every file under docs/ in memory; returns relpath -> content."""
    env = _jinja_env()
    env.globals["entry_icon"] = _icon_resolver(cfg)
    now_iso = now_iso or utc_now_iso()
    base_url = cfg["site_base_url"].rstrip("/")
    views = patch_view_list(patches)
    files: dict[str, str] = {}

    idx_tpl = env.get_template("index.html.j2")
    files["index.html"] = idx_tpl.render(
        patches=views, generated_at_utc=now_iso, asset_prefix=""
    )

    patch_tpl = env.get_template("patch.html.j2")
    for v in views:
        files[f"patch/{v['slug']}.html"] = patch_tpl.render(
            version=v["version"],
            updates=v["updates"],
            generated_at_utc=now_iso,
            asset_prefix="../",
            show_legend=any(_update_has_delta(u) for u in v["updates"]),
        )

    order = []
    for v in views:
        for u in v["updates"]:
            order.append((u["commit_time_utc"], u["update_id"], v, u))
    order.sort(key=lambda x: (x[0], x[1]), reverse=True)
    rss_items = []
    for _, _, v, u in order:
        rss_items.append(
            {
                "version": v["version"],
                "slug": v["slug"],
                "update_id": u["update_id"],
                "headline": u["headline"],
                "importance": u["importance"],
                "pub_date_rfc822": _rfc822(u["commit_time_utc"]),
                "summary_plain": _summary_plain(u),
            }
        )
    rss_tpl = env.get_template("rss.xml.j2")
    files["rss.xml"] = rss_tpl.render(
        base_url=base_url,
        last_build_date_rfc822=_rfc822(now_iso),
        items=rss_items,
        guid_prefix=cfg["github_repo"].split("/")[-1],
    )
    files[".nojekyll"] = ""
    files["assets/style.css"] = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    return files


def write_docs(files: dict[str, str], cfg: dict) -> dict:
    written = 0
    for rel, content in files.items():
        atomic_write_text(DOCS_DIR / rel, content)
        written += 1
    # remove stale patch pages
    patch_dir = DOCS_DIR / "patch"
    expected = {Path(rel).name for rel in files if rel.startswith("patch/")}
    if patch_dir.exists():
        for p in patch_dir.glob("*.html"):
            if p.name not in expected:
                p.unlink()
    return {"written": written, "patch_pages": len(expected)}


# ---------------------------------------------------------------------------
# Git operations
# ---------------------------------------------------------------------------

def unpushed_count(cfg: dict) -> int:
    has_upstream = run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], SITE_ROOT, cfg)
    if has_upstream.returncode != 0:
        proc = run_git(["rev-list", "--count", "HEAD", "--not", "--remotes"], SITE_ROOT, cfg)
        return int(proc.stdout.strip() or 0) if proc.returncode == 0 else 0
    proc = run_git(["rev-list", "--count", "@{u}..HEAD"], SITE_ROOT, cfg, check=True)
    return int(proc.stdout.strip() or 0)


def pull_rebase_and_push(cfg: dict) -> None:
    branch = cfg.get("repo_branch", "main")
    pr = run_git(["pull", "--rebase", "--autostash", "--no-edit", "origin", branch], SITE_ROOT, cfg, timeout=240)
    if pr.returncode != 0:
        run_git(["rebase", "--abort"], SITE_ROOT, cfg)
        raise PushError(f"git pull --rebase failed: {pr.stderr.strip()[:600]}")
    ps = run_git(["push", "origin", f"HEAD:{branch}"], SITE_ROOT, cfg, timeout=240)
    if ps.returncode != 0:
        raise PushError(f"git push failed: {ps.stderr.strip()[:600]}")


def push_only(cfg: dict) -> tuple[bool, int, str]:
    n = unpushed_count(cfg)
    if n == 0:
        return True, 0, "no unpushed commits"
    pull_rebase_and_push(cfg)
    left = unpushed_count(cfg)
    if left != 0:
        raise PushError(f"push reported success but {left} commits remain unpushed")
    return True, n, f"pushed {n} commit(s)"


# ---------------------------------------------------------------------------
# Accept flow
# ---------------------------------------------------------------------------

def _load_queue() -> dict:
    if not QUEUE_PATH.exists():
        raise ValidationError(f"queue not found: {QUEUE_PATH} (run extract.py first)")
    return json.loads(QUEUE_PATH.read_text(encoding="utf-8"))


def _state_pointer_for(item: dict, state: dict) -> str | None:
    """Queue items from the zh localization source track their own state pointer."""
    if item.get("source") == "zh_localization":
        return (state.get("zh_source") or {}).get("last_processed_sha")
    return state.get("last_processed_sha")


def accept_item(cfg: dict, index: int) -> dict:
    queue = _load_queue()
    items = queue.get("items") or []
    if index < 0 or index >= len(items):
        raise ValidationError(f"queue item index {index} out of range (0..{len(items)-1})")
    item = items[index]
    filename = item.get("filename")
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}

    # Idempotent shortcut: pointer already advanced past this item.
    if _state_pointer_for(item, state) == item.get("last_sha"):
        ok, n, msg = push_only(cfg)
        return {
            "status": "ALREADY_ACCEPTED",
            "version": item["version"],
            "filename": filename,
            "source": item.get("source"),
            "pushed": n > 0,
            "push_message": msg,
        }

    # Pointer-only zh-source item (no schinese token changes): advance the
    # zh pointer with a state-only commit, without touching the site content.
    if item.get("pointer_only"):
        now_iso = utc_now_iso()
        old_state_text = STATE_PATH.read_text(encoding="utf-8") if STATE_PATH.exists() else None
        new_state = dict(state)
        zh_state = dict(new_state.get("zh_source") or {})
        zh_state.setdefault("repo", item.get("source_repo") or "muk-as/DOTA2_CLIENT")
        zh_state["last_processed_sha"] = item["last_sha"]
        zh_state["updated_at_utc"] = now_iso
        new_state["zh_source"] = zh_state
        new_state["updated_at_utc"] = now_iso
        atomic_write_json(STATE_PATH, new_state)
        run_git(["add", "--", "data/state.json"], SITE_ROOT, cfg, check=True)
        status = run_git(["status", "--porcelain", "--", "data/state.json"], SITE_ROOT, cfg).stdout.strip()
        commit_sha = None
        if status:
            try:
                run_git(
                    ["commit", "-m", f"chore: advance zh localization pointer to {item['last_short_sha']}"],
                    SITE_ROOT,
                    cfg,
                    check=True,
                )
            except Exception:
                if old_state_text is not None:
                    atomic_write_text(STATE_PATH, old_state_text)
                raise
            commit_sha = run_git(["rev-parse", "HEAD"], SITE_ROOT, cfg, check=True).stdout.strip()
        unpushed = unpushed_count(cfg)
        pushed = False
        if unpushed > 0:
            pull_rebase_and_push(cfg)
            pushed = True
        return {
            "status": "ACCEPTED",
            "pointer_only": True,
            "version": item["version"],
            "filename": None,
            "mode": "pointer",
            "source": item.get("source"),
            "update_id": None,
            "importance": None,
            "commit_sha": commit_sha,
            "pushed": pushed,
            "docs_files": 0,
            "state_last_processed_sha": item["last_sha"],
        }

    # Payload-bearing items must name their target patch file.
    if not filename:
        raise ValidationError(f"queue item {index} is missing filename")
    slug = Path(filename).stem
    payload_path = Path(item["payload_path"])
    if item.get("model_required"):
        model_payload = resolve_path(cfg["work_dir"]) / "payloads" / filename
        if model_payload.exists():
            payload_path = model_payload
    if not payload_path.exists():
        raise ValidationError(f"payload not found: {payload_path}")
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"payload is not valid JSON: {exc}") from exc
    validate_payload_against_item(payload, item)

    patches, errors = load_all_patches()
    if errors:
        raise ValidationError("existing patch validation failed: " + "; ".join(errors[:5]))
    if item.get("mode") == "append":
        if slug not in patches:
            raise ValidationError(f"append target patches/{filename} does not exist")
        doc = patches[slug]
        existing_ids = [u["update_id"] for u in doc["updates"]]
        if payload["update_id"] in existing_ids:
            existing = next(u for u in doc["updates"] if u["update_id"] == payload["update_id"])
            if existing != payload:
                raise ValidationError(
                    f"refusing to overwrite existing update {payload['update_id']} with different content"
                )
            new_doc = doc
        else:
            new_doc = copy.deepcopy(doc)
            new_doc["updates"].append(payload)
    else:
        new_doc = {"schema_version": 1, "version": item["version"], "updates": [payload]}
        if slug in patches and patches[slug] != new_doc:
            raise ValidationError(f"patches/{filename} already exists with different content")

    validate_patch_doc(new_doc, slug)
    new_patches = dict(patches)
    new_patches[slug] = new_doc
    # duplicate update_id check across all docs
    seen = {}
    for s, d in new_patches.items():
        for u in d["updates"]:
            if u["update_id"] in seen:
                raise ValidationError(f"duplicate update_id {u['update_id']} ({s}, {seen[u['update_id']]})")
            seen[u["update_id"]] = s

    # Full static compile in memory first (validation + compile gate).
    now_iso = utc_now_iso()
    doc_files = compile_site(new_patches, cfg, now_iso=now_iso)

    # Persist patch file, docs, then advance state pointer.
    patch_file = PATCHES_DIR / filename
    old_state_text = STATE_PATH.read_text(encoding="utf-8") if STATE_PATH.exists() else None
    atomic_write_json(patch_file, new_doc)
    write_docs(doc_files, cfg)
    new_state = dict(state)
    new_state["updated_at_utc"] = now_iso
    if item.get("source") == "zh_localization":
        zh_state = dict(new_state.get("zh_source") or {})
        zh_state.setdefault("repo", item.get("source_repo") or "muk-as/DOTA2_CLIENT")
        zh_state["last_processed_sha"] = item["last_sha"]
        zh_state["updated_at_utc"] = now_iso
        new_state["zh_source"] = zh_state
    else:
        new_state["last_processed_sha"] = item["last_sha"]
        new_state["last_version"] = item["version"]
    atomic_write_json(STATE_PATH, new_state)

    # Commit & push.
    run_git(["add", "-A", "docs", "data"], SITE_ROOT, cfg, check=True)
    status = run_git(["status", "--porcelain", "--", "docs", "data"], SITE_ROOT, cfg).stdout.strip()
    commit_sha = None
    if status:
        kind = "append" if item.get("mode") == "append" else "add"
        hint = "official-zh-localization" if item.get("source") == "zh_localization" else item["importance_hint"]
        msg = f"update: v{item['version']} {item['last_short_sha']} ({kind}, {hint})"
        try:
            run_git(["commit", "-m", msg], SITE_ROOT, cfg, check=True)
        except Exception:
            if old_state_text is not None:
                atomic_write_text(STATE_PATH, old_state_text)
            raise
        commit_sha = run_git(["rev-parse", "HEAD"], SITE_ROOT, cfg, check=True).stdout.strip()
    # push (may raise PushError -> local commit kept, state advanced locally)
    unpushed = unpushed_count(cfg)
    pushed = False
    if unpushed > 0:
        pull_rebase_and_push(cfg)
        pushed = True
    return {
        "status": "ACCEPTED",
        "version": item["version"],
        "filename": filename,
        "mode": item.get("mode"),
        "source": item.get("source"),
        "update_id": payload["update_id"],
        "importance": payload["importance"],
        "commit_sha": commit_sha,
        "pushed": pushed,
        "docs_files": len(doc_files),
        "state_last_processed_sha": item["last_sha"],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    started = time.time()
    cfg = load_config()
    mode = None
    arg = None
    if "--accept" in argv:
        mode = "accept"
        arg = int(argv[argv.index("--accept") + 1])
    elif "--push-only" in argv:
        mode = "push-only"
    elif "--rebuild" in argv:
        mode = "rebuild"
    elif "--validate" in argv:
        mode = "validate"
    else:
        print(__doc__)
        return 2

    status = "ERROR"
    err = None
    versions: list[str] = []
    pushed: bool | None = None
    out: dict = {}
    code = 0
    try:
        if mode == "validate":
            patches, errors = load_all_patches()
            if errors:
                raise ValidationError("; ".join(errors))
            out = {"status": "VALID", "patches": len(patches), "updates": sum(len(d["updates"]) for d in patches.values())}
            status = "VALID"
        elif mode == "rebuild":
            patches, errors = load_all_patches()
            if errors:
                raise ValidationError("; ".join(errors))
            files = compile_site(patches, cfg)
            write_docs(files, cfg)
            out = {"status": "REBUILT", "patches": len(patches), "docs_files": len(files)}
            status = "REBUILT"
        elif mode == "push-only":
            ok, n, msg = push_only(cfg)
            pushed = n > 0
            out = {"status": "PUSHED" if n > 0 else "NOOP", "pushed": n > 0, "message": msg}
            status = out["status"]
        elif mode == "accept":
            res = accept_item(cfg, arg)
            out = res
            status = res["status"]
            versions = [res["version"]]
            pushed = res.get("pushed")
        print(json.dumps(out, ensure_ascii=False, indent=2))
    except ValidationError as exc:
        err = f"ValidationError: {exc}"
        out = {"status": "VALIDATION_FAILED", "error": str(exc)}
        status = "VALIDATION_FAILED"
        code = 2
        print(json.dumps(out, ensure_ascii=False, indent=2))
    except PushError as exc:
        err = f"PushError: {exc}"
        out = {"status": "PUSH_FAILED", "error": str(exc), "note": "local commit kept; rerun extract.py or build_publish.py --push-only"}
        status = "PUSH_FAILED"
        code = 2
        print(json.dumps(out, ensure_ascii=False, indent=2))
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        out = {"status": "ERROR", "error": err}
        status = "ERROR"
        code = 2
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        append_heartbeat(cfg, "build_publish", started, status, versions=versions, pushed=pushed, error=err, extra={"mode": mode, "arg": arg})
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
