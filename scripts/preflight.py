#!/usr/bin/env python3
"""Preflight checks before a pipeline run (read-only).

Verifies: python, jinja2, vdf, disk space, site git upstream state, upstream
mirror, glossary cache, credential availability (SSH deploy key or gh HTTPS).

Exit 0 if all required checks pass, 1 otherwise. Outputs JSON summary.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    SITE_ROOT,
    append_heartbeat,
    free_gb,
    load_config,
    resolve_path,
    run_git,
)

REQUIRED_GLOSSARY_PAIRS = 146000


def main() -> int:
    started = time.time()
    cfg = load_config()
    checks: list[dict] = []
    ok_all = True

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        nonlocal ok_all
        checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})
        if required and not ok:
            ok_all = False

    try:
        import jinja2

        add("python_jinja2", True, f"jinja2 {jinja2.__version__} on Python {sys.version.split()[0]}")
    except Exception as exc:  # noqa: BLE001
        add("python_jinja2", False, str(exc))

    try:
        import vdf  # type: ignore

        add("vdf_library", True, f"vdf {getattr(vdf, '__version__', '?')}")
    except Exception as exc:  # noqa: BLE001
        add("vdf_library", False, f"{exc} (sync_glossary would fall back to built-in parser)", required=False)

    gb = free_gb(SITE_ROOT)
    add("disk_free", gb >= float(cfg.get("min_free_gb", 5)), f"{gb:.1f} GiB free (min {cfg.get('min_free_gb')})")

    upstream = resolve_path(cfg["upstream_path"])
    add("upstream_repo", (upstream / ".git").exists(), str(upstream))

    site_head = run_git(["rev-parse", "--verify", "HEAD"], SITE_ROOT, cfg)
    add("site_git_repo", site_head.returncode == 0, "HEAD " + site_head.stdout.strip()[:12] if site_head.returncode == 0 else site_head.stderr.strip()[:120])
    branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"], SITE_ROOT, cfg).stdout.strip()
    add("site_branch", branch == cfg.get("repo_branch", "main"), f"branch={branch}")
    remote = run_git(["remote", "get-url", "origin"], SITE_ROOT, cfg)
    add("site_remote", remote.returncode == 0, remote.stdout.strip() or remote.stderr.strip()[:120])

    # Credentials: SSH deploy key if present & remote is SSH (or sshCommand), else gh HTTPS.
    ssh_key = resolve_path(cfg.get("ssh_key_path", "")) if cfg.get("ssh_key_path") else None
    ssh_ok = ssh_key is not None and ssh_key.exists() and (ssh_key.stat().st_mode & 0o077) == 0
    remote_url = remote.stdout.strip() if remote.returncode == 0 else ""
    if remote_url.startswith("git@"):
        probe = subprocess.run(
            ["ssh", "-i", str(ssh_key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
             "-o", "StrictHostKeyChecking=accept-new", "-T", "git@github.com"],
            capture_output=True, text=True, timeout=25,
        ) if ssh_key and ssh_key.exists() else None
        ok = bool(probe and "successfully authenticated" in (probe.stdout + probe.stderr).lower())
        add("git_auth_ssh_deploy_key", ok and ssh_ok, f"key={ssh_key} exists={bool(ssh_key and ssh_key.exists())} perms600={ssh_ok} probe={(probe.stdout + probe.stderr).strip()[:120] if probe else 'no key'}")
    else:
        probe = subprocess.run(
            ["gh", "auth", "status"], capture_output=True, text=True, timeout=20,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        detail = (probe.stdout + probe.stderr).strip().splitlines()
        add("git_auth_gh_https", probe.returncode == 0, (detail[1] if len(detail) > 1 else "")[:160])

    gp = resolve_path(cfg["glossary_path"])
    if gp.exists():
        try:
            g = json.loads(gp.read_text(encoding="utf-8"))
            matched = g.get("meta", {}).get("counts", {}).get("matched", 0)
            add("glossary_cache", matched >= REQUIRED_GLOSSARY_PAIRS, f"matched={matched} client_version={g.get('meta', {}).get('client_version')} size={gp.stat().st_size}")
        except Exception as exc:  # noqa: BLE001
            add("glossary_cache", False, f"unreadable: {exc}")
    else:
        add("glossary_cache", False, f"missing: {gp} (run sync_glossary.py)")

    zc = cfg.get("zh_source") or {}
    if zc.get("enabled", True):
        try:
            st = json.loads((SITE_ROOT / "data" / "state.json").read_text(encoding="utf-8"))
            zptr = (st.get("zh_source") or {}).get("last_processed_sha")
            add(
                "zh_source_state",
                bool(zptr),
                f"repo={zc.get('repo', 'muk-as/DOTA2_CLIENT')} baseline={str(zptr)[:12]}",
            )
        except Exception as exc:  # noqa: BLE001
            add("zh_source_state", False, f"state unreadable: {exc}")

    out = {"status": "OK" if ok_all else "FAILED", "checks": checks}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    append_heartbeat(cfg, "preflight", started, out["status"])
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
