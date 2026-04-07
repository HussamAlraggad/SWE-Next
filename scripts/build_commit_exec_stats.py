#!/usr/bin/env python3
"""
Aggregate per-repo execution summaries under outputs/exec_summaries/*_exec_summary.jsonl
into a single JSON report.

Output schema (per repo):
  {
    "total_exec": <int>,
    "FAIL_AT_SETUP": <int>,
    "FAIL_AT_TEST_RUN": <int>,
    "NEW_COMMIT_WORSE": <int>,
    "NEW_COMMIT_SAME": <int>,      # normalized from NEW_COMMIT_NOT_BETTER
    "NEW_COMMIT_BETTER": <int>
  }
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
import os
import subprocess


KNOWN_KEYS = (
    "FAIL_AT_SETUP",
    "FAIL_AT_TEST_RUN",
    "NEW_COMMIT_WORSE",
    "NEW_COMMIT_SAME",
    "NEW_COMMIT_BETTER",
)


def _repo_name_from_path(path: Path) -> str:
    name = path.name
    suffix = "_exec_summary.jsonl"
    if name.endswith(suffix):
        return name[: -len(suffix)]
    return path.stem


def _normalize_exec_type(exec_type: str) -> str:
    if exec_type == "NEW_COMMIT_NOT_BETTER":
        return "NEW_COMMIT_SAME"
    return exec_type


def build_stats(exec_summaries_dir: Path, *, include_empty: bool) -> dict[str, dict]:
    stats: dict[str, dict] = {}
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {k: 0 for k in KNOWN_KEYS})
    totals: dict[str, int] = defaultdict(int)

    for path in sorted(exec_summaries_dir.glob("*_exec_summary.jsonl")):
        if not include_empty and path.stat().st_size == 0:
            continue

        fallback_repo = _repo_name_from_path(path)
        try:
            fh = path.open("r", encoding="utf-8")
        except OSError:
            continue

        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue

                repo = row.get("repo_name")
                if not isinstance(repo, str) or not repo.strip():
                    repo = fallback_repo

                totals[repo] += 1

                exec_type = row.get("exec_type")
                if isinstance(exec_type, str):
                    key = _normalize_exec_type(exec_type.strip())
                    if key in counts[repo]:
                        counts[repo][key] += 1

    for repo in sorted(totals.keys()):
        stats[repo] = {
            "total_exec": int(totals[repo]),
            **{k: int(counts[repo].get(k, 0)) for k in KNOWN_KEYS},
        }

    if include_empty:
        # Include repos that only had an empty summary file.
        for path in sorted(exec_summaries_dir.glob("*_exec_summary.jsonl")):
            repo = _repo_name_from_path(path)
            if repo in stats:
                continue
            stats[repo] = {"total_exec": 0, **{k: 0 for k in KNOWN_KEYS}}

    return stats


def _normalize_github_origin(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    url = url.removesuffix(".git")
    if url.startswith("git@github.com:"):
        return url[len("git@github.com:") :]
    if url.startswith("ssh://git@github.com/"):
        return url[len("ssh://git@github.com/") :]
    if url.startswith("https://github.com/"):
        return url[len("https://github.com/") :]
    if url.startswith("http://github.com/"):
        return url[len("http://github.com/") :]
    return ""


def _repo_slug_from_upstream(repo_key: str, *, upstream_root: Path) -> str:
    repo_key = (repo_key or "").strip()
    if not repo_key:
        return ""
    repo_dir = upstream_root / repo_key
    if not (repo_dir / ".git").exists():
        return ""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_dir), "config", "--get", "remote.origin.url"],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="ignore")
    except Exception:
        return ""
    return _normalize_github_origin(out.strip())


def main() -> None:
    ap = argparse.ArgumentParser(description="Build outputs/commit_exec_stats.json from outputs/exec_summaries/*_exec_summary.jsonl")
    ap.add_argument("--exec-summaries-dir", default="outputs/exec_summaries", help="Directory containing *_exec_summary.jsonl files.")
    ap.add_argument("--output-path", default="outputs/commit_exec_stats.json", help="Where to write the aggregated JSON.")
    ap.add_argument(
        "--key-mode",
        choices=("repo_slug", "repo_key"),
        default="repo_slug",
        help="Key output JSON by GitHub slug (owner/repo) or by internal repo key (default: repo_slug).",
    )
    ap.add_argument(
        "--also-write-repo-key-path",
        default="",
        help="If set, also write a repo_key-keyed JSON report at this path.",
    )
    ap.add_argument("--include-empty", action=argparse.BooleanOptionalAction, default=False, help="Include repos with empty summary files.")
    ap.add_argument(
        "--write-compat-link",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Also write a compatibility symlink at <exec_summaries_dir>/commit_exec_stats.json (default: false).",
    )
    args = ap.parse_args()

    exec_dir = Path(args.exec_summaries_dir)
    if not exec_dir.is_dir():
        raise SystemExit(f"exec summaries dir not found: {exec_dir}")

    stats_by_key = build_stats(exec_dir, include_empty=bool(args.include_empty))

    upstream_root = Path("outputs") / "upstream_repos"
    if args.key_mode == "repo_slug":
        stats_by_slug: dict[str, dict] = {}
        for repo_key, payload in stats_by_key.items():
            slug = _repo_slug_from_upstream(repo_key, upstream_root=upstream_root) or repo_key
            # Merge on collision (should be rare; happens when multiple local dirs point to same origin).
            if slug in stats_by_slug:
                prev = stats_by_slug[slug]
                prev["total_exec"] = int(prev.get("total_exec", 0)) + int(payload.get("total_exec", 0))
                for k in KNOWN_KEYS:
                    prev[k] = int(prev.get(k, 0)) + int(payload.get(k, 0))
            else:
                stats_by_slug[slug] = payload
        stats = stats_by_slug
    else:
        stats = stats_by_key

    out_path = Path(args.output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(stats, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.also_write_repo_key_path:
        key_path = Path(args.also_write_repo_key_path)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(json.dumps(stats_by_key, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.write_compat_link:
        # Best-effort compatibility: also expose the report at
        # outputs/exec_summaries/commit_exec_stats.json (as a symlink) so older
        # tooling/users can still find it.
        try:
            link_path = exec_dir / "commit_exec_stats.json"
            link_path.parent.mkdir(parents=True, exist_ok=True)
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            rel_target = os.path.relpath(out_path.resolve(), link_path.parent.resolve())
            link_path.symlink_to(rel_target)
        except Exception:
            pass

    print(f"[ok] wrote {len(stats)} repos to {out_path}")
    if args.also_write_repo_key_path:
        print(f"[ok] wrote {len(stats_by_key)} repos to {Path(args.also_write_repo_key_path)}")


if __name__ == "__main__":
    main()
