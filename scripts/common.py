"""Shared helpers for the Dota 2 update tracker scripts."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SITE_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = SITE_ROOT / "config.json"
DEFAULT_CONFIG = {
    "site_base_url": "https://sunkaiiii.github.io/dota2-updates",
    "github_repo": "sunkaiiii/dota2-updates",
    "repo_branch": "main",
    "upstream_path": "../upstream/GameTracking-Dota2",
    "upstream_remote": "origin",
    "upstream_branch": "master",
    "glossary_path": "../cache/glossary.json",
    "glossary_report_path": "../cache/glossary_report.json",
    "work_dir": "../cache/work",
    "logs_dir": "../logs",
    "dota2_client_dir": "~/Library/Application Support/Steam/steamapps/common/dota 2 beta",
    "max_nontrivial_per_run": 3,
    "map_reduce_threshold_chars": 30000,
    "max_file_diff_chars": 14000,
    "min_free_gb": 5,
    "ssh_key_path": "../.keys/dota2_updates_deploy_key",
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return cfg


def resolve_path(value: str | os.PathLike) -> Path:
    p = Path(os.path.expanduser(str(value)))
    if not p.is_absolute():
        p = (SITE_ROOT / p).resolve()
    return p


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, obj: object) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def git_env(cfg: dict | None = None, extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_EDITOR", "true")
    env.setdefault("GIT_PAGER", "cat")
    cfg = cfg or load_config()
    ssh_key = resolve_path(cfg.get("ssh_key_path", "")) if cfg.get("ssh_key_path") else None
    if ssh_key and ssh_key.exists():
        env.setdefault(
            "GIT_SSH_COMMAND",
            f"ssh -i '{ssh_key}' -o IdentitiesOnly=yes -o BatchMode=yes "
            "-o StrictHostKeyChecking=accept-new",
        )
    if extra:
        env.update(extra)
    return env


def run_git(
    args: list[str],
    cwd: str | os.PathLike,
    cfg: dict | None = None,
    check: bool = False,
    timeout: int | None = None,
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=git_env(cfg, extra_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()[:500]}"
        )
    return proc


def git_stdout(args: list[str], cwd: str | os.PathLike, cfg: dict | None = None, **kw) -> str:
    return run_git(args, cwd, cfg, check=True, **kw).stdout.strip()


def free_gb(path: str | os.PathLike) -> float:
    usage = shutil.disk_usage(str(path))
    return usage.free / (1024**3)


def append_heartbeat(
    cfg: dict,
    script: str,
    started: float,
    status: str,
    versions: list | None = None,
    pushed: bool | None = None,
    model_required: int | None = None,
    error: str | None = None,
    extra: dict | None = None,
) -> dict:
    """Append one run record to logs/heartbeat.jsonl (file-locked)."""
    logs_dir = resolve_path(cfg.get("logs_dir", "../logs"))
    logs_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    record = {
        "ts_utc": utc_now_iso(),
        "script": script,
        "started_at_utc": datetime.fromtimestamp(started, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "ended_at_utc": datetime.fromtimestamp(now, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "duration_ms": int(round((now - started) * 1000)),
        "status": status,
    }
    if versions is not None:
        record["versions"] = versions
    if pushed is not None:
        record["pushed"] = pushed
    if model_required is not None:
        record["model_required"] = model_required
    if error:
        record["error"] = error[:2000]
    if extra:
        record.update(extra)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    hb_path = logs_dir / "heartbeat.jsonl"
    with open(hb_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return record


def fail(message: str, code: int = 2) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)
