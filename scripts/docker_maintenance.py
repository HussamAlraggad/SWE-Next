#!/usr/bin/env python3
"""
Lightweight Docker disk maintenance helpers for SWE-Next2.

Goals:
  - Prevent /data/docker (overlay2/build cache) from growing without bound during long runs.
  - Provide safe-by-default pruning (BuildKit cache), with locking to avoid concurrent prunes.

Notes:
  - BuildKit cache is typically the biggest contributor (TB-scale). `docker builder prune -af`
    is safe in the sense that it doesn't delete images/containers, but it can slow future builds.
  - We intentionally do NOT prune images/containers by default; callers can remove tags explicitly.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _state_path() -> Path:
    p = _repo_root() / "outputs" / "logs" / "docker_maintenance_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def _file_lock(lock_path: Path):
    import fcntl

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _docker_root_dir() -> Path | None:
    proc = subprocess.run(
        ["docker", "info", "--format", "{{.DockerRootDir}}"],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return Path(out) if out else None


def _read_state() -> dict:
    p = _state_path()
    if not p.is_file():
        return {"pushes_since_prune": 0, "last_prune_ts": 0}
    try:
        s = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"pushes_since_prune": 0, "last_prune_ts": 0}
    if not isinstance(s, dict):
        return {"pushes_since_prune": 0, "last_prune_ts": 0}
    s.setdefault("pushes_since_prune", 0)
    s.setdefault("last_prune_ts", 0)
    return s


def _write_state(state: dict) -> None:
    _state_path().write_text(json.dumps(state, indent=2), encoding="utf-8")


def _bytes_to_gb(b: int) -> float:
    return b / (1024**3)


def maybe_prune_build_cache(
    *,
    record_push: bool,
    prune_after_push: bool,
    min_free_gb: int,
    min_free_percent: int,
    max_pushes_between_prunes: int,
    verbose: bool = True,
) -> bool:
    """
    Returns True if we ran a prune.
    """
    if record_push and not prune_after_push:
        return False

    lock_path = Path(os.environ.get("SWE_NEXT2_DOCKER_PRUNE_LOCK", "/tmp/swe_next2_docker_prune.lock"))
    with _file_lock(lock_path):
        state = _read_state()
        if record_push:
            state["pushes_since_prune"] = int(state.get("pushes_since_prune", 0)) + 1

        docker_root = _docker_root_dir()
        if docker_root is None:
            if verbose:
                print("[docker-maint] docker info failed; skipping prune decision")
            _write_state(state)
            return False

        usage = shutil.disk_usage(docker_root)
        free_gb = _bytes_to_gb(int(usage.free))
        free_pct = int((usage.free / usage.total) * 100) if usage.total else 0

        pushes_since = int(state.get("pushes_since_prune", 0))
        should_prune = False
        reason = ""

        if max_pushes_between_prunes > 0 and pushes_since >= max_pushes_between_prunes:
            should_prune = True
            reason = f"pushes_since_prune={pushes_since} >= {max_pushes_between_prunes}"
        if min_free_gb > 0 and free_gb < float(min_free_gb):
            should_prune = True
            reason = f"free_gb={free_gb:.1f} < {min_free_gb}"
        if min_free_percent > 0 and free_pct < int(min_free_percent):
            should_prune = True
            reason = f"free_pct={free_pct}% < {min_free_percent}%"

        if not should_prune:
            if verbose:
                print(
                    f"[docker-maint] no prune (free={free_gb:.1f}GB {free_pct}%, pushes_since_prune={pushes_since})"
                )
            _write_state(state)
            return False

        if verbose:
            print(
                f"[docker-maint] pruning build cache: {reason} "
                f"(free={free_gb:.1f}GB {free_pct}%, pushes_since_prune={pushes_since})"
            )

        # Prune build cache (largest contributor).
        subprocess.run(["docker", "builder", "prune", "-af"], text=True)

        state["pushes_since_prune"] = 0
        state["last_prune_ts"] = int(time.time())
        _write_state(state)
        return True


def main() -> None:
    ap = argparse.ArgumentParser(description="SWE-Next2 Docker maintenance helper.")
    ap.add_argument("--record-push", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument(
        "--prune-after-push",
        action=argparse.BooleanOptionalAction,
        default=bool(int(os.environ.get("R2EGYM_DOCKER_PRUNE_AFTER_PUSH", "1"))),
    )
    ap.add_argument(
        "--min-free-gb",
        type=int,
        default=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_GB", "200")),
    )
    ap.add_argument(
        "--min-free-percent",
        type=int,
        default=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_PERCENT", "5")),
    )
    ap.add_argument(
        "--max-pushes-between-prunes",
        type=int,
        default=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MAX_PUSHES_BETWEEN", "50")),
    )
    args = ap.parse_args()

    pruned = maybe_prune_build_cache(
        record_push=bool(args.record_push),
        prune_after_push=bool(args.prune_after_push),
        min_free_gb=int(args.min_free_gb),
        min_free_percent=int(args.min_free_percent),
        max_pushes_between_prunes=int(args.max_pushes_between_prunes),
        verbose=True,
    )
    raise SystemExit(0 if pruned else 0)


if __name__ == "__main__":
    main()

