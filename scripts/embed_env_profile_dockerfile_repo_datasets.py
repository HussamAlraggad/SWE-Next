#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

_ENV_PROFILE_RE = re.compile(r"R2EGYM_ENV_PROFILE(?:\s*=\s*|\s+)([^\s\\\"]+)")
_FROM_RE = re.compile(r"(?im)^\\s*FROM\\s+([^\\s]+)")


def _extract_env_profile(dockerfile: str) -> str | None:
    if not dockerfile:
        return None
    m = _ENV_PROFILE_RE.search(dockerfile)
    return m.group(1) if m else None


def _load_env_profile_dockerfile(
    env_docker_dir: Path,
    repo_key: str,
    env_profile: str,
    cache: dict[tuple[str, str], str | None],
) -> str | None:
    cache_key = (repo_key, env_profile)
    if cache_key in cache:
        return cache[cache_key]

    dockerfile_path = env_docker_dir / repo_key / env_profile / "Dockerfile"
    if not dockerfile_path.is_file():
        cache[cache_key] = None
        return None

    cache[cache_key] = dockerfile_path.read_text(encoding="utf-8", errors="ignore")
    return cache[cache_key]

def _extract_python_base_image(dockerfile: str) -> str | None:
    if not dockerfile:
        return None
    m = _FROM_RE.search(dockerfile)
    if not m:
        return None
    return m.group(1).strip() or None


def _load_env_profile_record(
    env_profiles_dir: Path, repo_key: str
) -> dict[str, Any] | None:
    cfg_path = env_profiles_dir / f"{repo_key}_env_profiles.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _load_env_profile_pip_installs(
    env_profiles_dir: Path, repo_key: str, profile: str
) -> tuple[list[str], str | None]:
    """
    Returns: (pip_installs_merged, python_base_image)
    """
    data = _load_env_profile_record(env_profiles_dir, repo_key) or {}
    env_cfg = data.get(profile)
    if not isinstance(env_cfg, dict):
        env_cfg = data.get(f"{repo_key}_default")
    if not isinstance(env_cfg, dict):
        env_cfg = {}

    pip_installs = env_cfg.get("pip_installs", [])
    if not isinstance(pip_installs, list):
        pip_installs = []
    extra = env_cfg.get("extra_pip_installs", [])
    if not isinstance(extra, list):
        extra = []

    merged: list[str] = []
    seen: set[str] = set()
    for item in list(pip_installs) + list(extra):
        if not isinstance(item, str):
            continue
        s = item.strip()
        if not s:
            continue
        # Repo-local specs are not meaningful when building a standalone env image.
        if s.startswith("."):
            continue
        if s in seen:
            continue
        seen.add(s)
        merged.append(s)

    python_base_image = env_cfg.get("python_base_image")
    if not isinstance(python_base_image, str) or not python_base_image.strip():
        python_base_image = None
    return merged, python_base_image


def _insert_after_key(row: dict[str, Any], after_key: str, key: str, value: Any) -> dict[str, Any]:
    if key in row:
        row = dict(row)
        row.pop(key, None)
    out: dict[str, Any] = {}
    inserted = False
    for k, v in row.items():
        out[k] = v
        if k == after_key:
            out[key] = value
            inserted = True
    if not inserted:
        out[key] = value
    return out


def _rewrite_jsonl(
    path: Path,
    repo_key: str,
    env_docker_dir: Path,
    env_profiles_dir: Path,
    cache: dict[tuple[str, str], str | None],
    *,
    dry_run: bool,
) -> tuple[int, int, int]:
    """
    Returns: (total_rows, updated_rows, error_rows)
    """
    total = 0
    updated = 0
    errors = 0

    if not path.is_file() or path.stat().st_size == 0:
        return total, updated, errors

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.parent.mkdir(parents=True, exist_ok=True)

    changed = False
    with path.open("r", encoding="utf-8", errors="ignore") as inp, tmp_path.open(
        "w", encoding="utf-8"
    ) as out:
        for line in inp:
            raw = line.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except Exception:
                errors += 1
                continue
            if not isinstance(row, dict):
                errors += 1
                continue
            total += 1

            dockerfile = row.get("dockerfile")
            if isinstance(dockerfile, str) and dockerfile:
                env_profile = _extract_env_profile(dockerfile)
                env_profile_dockerfile: str | None = None
                pip_installs: list[str] | None = None
                python_base_image: str | None = None
                if env_profile:
                    env_profile_dockerfile = _load_env_profile_dockerfile(
                        env_docker_dir, repo_key, env_profile, cache
                    )
                    pip_installs, python_base_image = _load_env_profile_pip_installs(
                        env_profiles_dir, repo_key, env_profile
                    )
                python_base_image = (
                    python_base_image
                    or _extract_python_base_image(dockerfile)
                    or "python:3.11-slim"
                )
                new_row = _insert_after_key(
                    row,
                    after_key="dockerfile",
                    key="env_profile_dockerfile",
                    value=env_profile_dockerfile,
                )
                new_row = _insert_after_key(
                    new_row,
                    after_key="env_profile_dockerfile",
                    key="env_profile",
                    value=env_profile,
                )
                new_row = _insert_after_key(
                    new_row,
                    after_key="env_profile",
                    key="env_profile_pip_installs",
                    value=pip_installs,
                )
                new_row = _insert_after_key(
                    new_row,
                    after_key="env_profile_pip_installs",
                    key="env_profile_python_base_image",
                    value=python_base_image,
                )
                if new_row != row:
                    updated += 1
                    changed = True
                row = new_row

            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    if dry_run:
        tmp_path.unlink(missing_ok=True)
        return total, updated, errors

    if changed:
        tmp_path.replace(path)
    else:
        tmp_path.unlink(missing_ok=True)

    return total, updated, errors


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Embed env profile Dockerfiles next to `dockerfile` for each *_pr*.jsonl under outputs/repo_datasets."
        )
    )
    ap.add_argument(
        "--repo-datasets-dir",
        type=Path,
        default=Path("outputs/repo_datasets"),
        help="Directory containing *_pr*.jsonl files (default: outputs/repo_datasets)",
    )
    ap.add_argument(
        "--env-docker-dir",
        type=Path,
        default=Path("outputs/env_docker"),
        help="Directory containing env dockerfiles (default: outputs/env_docker)",
    )
    ap.add_argument(
        "--env-profiles-dir",
        type=Path,
        default=Path("outputs/env_profiles"),
        help="Directory containing env profiles JSON (default: outputs/env_profiles)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report changes without modifying files",
    )
    ap.add_argument(
        "--repo-key",
        type=str,
        default=None,
        help="Only process this repo_key (matches <repo_key>_pr*.jsonl)",
    )
    args = ap.parse_args()

    repo_datasets_dir: Path = args.repo_datasets_dir
    env_docker_dir: Path = args.env_docker_dir
    env_profiles_dir: Path = args.env_profiles_dir

    if not repo_datasets_dir.is_dir():
        raise SystemExit(f"[error] repo_datasets_dir not found: {repo_datasets_dir}")

    if args.repo_key:
        pr_paths = sorted(repo_datasets_dir.glob(f"{args.repo_key}_pr*.jsonl"))
    else:
        pr_paths = sorted(repo_datasets_dir.glob("*_pr*.jsonl"))
    if not pr_paths:
        raise SystemExit(f"[error] no *_pr*.jsonl found under {repo_datasets_dir}")

    cache: dict[tuple[str, str], str | None] = {}

    total_files = 0
    changed_files = 0
    total_rows = 0
    updated_rows = 0
    error_rows = 0

    for path in pr_paths:
        # repo_key is filename prefix before _pr.jsonl / _pr_lite.jsonl / etc
        name = path.name
        if "_pr" not in name:
            continue
        repo_key = name.split("_pr", 1)[0]

        t, u, e = _rewrite_jsonl(
            path,
            repo_key,
            env_docker_dir,
            env_profiles_dir,
            cache,
            dry_run=args.dry_run,
        )
        total_files += 1
        total_rows += t
        updated_rows += u
        error_rows += e
        if u:
            changed_files += 1

    mode = "dry_run" if args.dry_run else "updated"
    print(
        f"[ok] mode={mode}"
        f" total_files={total_files}"
        f" changed_files={changed_files}"
        f" total_rows={total_rows}"
        f" updated_rows={updated_rows}"
        f" error_rows={error_rows}"
    )


if __name__ == "__main__":
    main()
