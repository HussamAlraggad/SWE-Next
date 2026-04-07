#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Iterable

from docker_ref_utils import dockerhub_repo_for_repo_key


def _default_namespace() -> str:
    return (
        os.environ.get("PR_DOCKERHUB_NAMESPACE")
        or os.environ.get("DOCKERHUB_NAMESPACE")
        or os.environ.get("DOCKERHUB_USERNAME")
        or ""
    ).strip()


def _default_suffix() -> str:
    return (os.environ.get("PR_DOCKERHUB_SUFFIX") or os.environ.get("DOCKERHUB_SUFFIX") or "-final").strip()


def _is_blank_problem_statement(v: object) -> bool:
    if v is None:
        return True
    if not isinstance(v, str):
        return False
    s = v.strip()
    return s == "" or s.upper() == "BLANK"


def _iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if isinstance(obj, dict):
                yield obj


def _load_new_commit_better_hashes(exec_summary_path: Path) -> list[str]:
    commits: list[str] = []
    if not exec_summary_path.is_file() or exec_summary_path.stat().st_size == 0:
        return commits
    for row in _iter_jsonl(exec_summary_path):
        if row.get("exec_type") != "NEW_COMMIT_BETTER":
            continue
        for k in ("new_commit_hash", "commit_hash", "pr_commit_hash"):
            ch = row.get(k)
            if isinstance(ch, str) and ch:
                commits.append(ch)
                break
    # preserve order, de-dupe
    return list(dict.fromkeys(commits))


def main() -> int:
    ap = argparse.ArgumentParser(
        description=(
            "Finalize a per-repo outputs/repo_datasets/<repo>_pr.jsonl:\n"
            "- rewrite docker_image to Docker Hub tags (<ns>/<repo_lower><suffix>:<commit>)\n"
            "- validate NEW_COMMIT_BETTER rows have non-BLANK problem_statement\n"
        )
    )
    ap.add_argument("--repo-name", required=True, help="Repo key (e.g. ytdlp)")
    ap.add_argument(
        "--repo-pr-path",
        type=Path,
        default=None,
        help="Path to <repo>_pr.jsonl (default: outputs/repo_datasets/<repo>_pr.jsonl)",
    )
    ap.add_argument(
        "--exec-summary-path",
        type=Path,
        default=None,
        help="Path to <repo>_exec_summary.jsonl (default: outputs/exec_summaries/<repo>_exec_summary.jsonl)",
    )
    ap.add_argument(
        "--dockerhub-namespace",
        default=_default_namespace(),
        help="Docker Hub namespace (default: PR_DOCKERHUB_NAMESPACE/DOCKERHUB_NAMESPACE/DOCKERHUB_USERNAME).",
    )
    ap.add_argument(
        "--dockerhub-suffix",
        default=_default_suffix(),
        help="Docker Hub repo suffix appended to repo (default: PR_DOCKERHUB_SUFFIX/DOCKERHUB_SUFFIX/-final).",
    )
    ap.add_argument(
        "--rewrite-docker-image",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Rewrite docker_image to Docker Hub tags (default: true).",
    )
    ap.add_argument(
        "--require-hub-docker-image",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fail if dockerhub namespace is missing or docker_image remains local/other (default: true).",
    )
    ap.add_argument(
        "--require-problem-statement",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fail if NEW_COMMIT_BETTER rows have BLANK problem_statement (default: true).",
    )
    args = ap.parse_args()

    repo = str(args.repo_name).strip()
    if not repo:
        raise SystemExit(2)

    repo_pr_path = args.repo_pr_path
    if repo_pr_path is None:
        repo_pr_path = Path("outputs") / "repo_datasets" / f"{repo}_pr.jsonl"
    exec_summary_path = args.exec_summary_path
    if exec_summary_path is None:
        exec_summary_path = Path("outputs") / "exec_summaries" / f"{repo}_exec_summary.jsonl"

    if not repo_pr_path.is_file():
        msg = f"repo pr.jsonl not found: {repo_pr_path}"
        if args.require_hub_docker_image or args.require_problem_statement:
            print(f"[error] {msg}")
            return 1
        print(f"[skip] {msg}")
        return 0

    namespace = str(args.dockerhub_namespace or "").strip()
    suffix = str(args.dockerhub_suffix or "").strip()
    dockerhub_repo = dockerhub_repo_for_repo_key(namespace=namespace, repo_key=repo, suffix=suffix) if namespace else ""

    if args.require_hub_docker_image and not dockerhub_repo:
        print(
            f"[error] require-hub-docker-image but dockerhub namespace is empty "
            f"(repo={repo}, set PR_DOCKERHUB_NAMESPACE/DOCKERHUB_NAMESPACE/DOCKERHUB_USERNAME)"
        )
        return 2

    if args.require_problem_statement and not exec_summary_path.is_file():
        print(f"[error] require-problem-statement but exec summary not found: {exec_summary_path}")
        return 1

    ncb_commits = _load_new_commit_better_hashes(exec_summary_path)
    ncb_set = set(ncb_commits)

    tmp_path = repo_pr_path.with_suffix(repo_pr_path.suffix + ".tmp")
    total = 0
    docker_updated = 0
    non_hub = 0

    ncb_row_by_commit: dict[str, dict[str, Any]] = {}
    ncb_missing_rows = 0
    ncb_blank_ps = 0

    with repo_pr_path.open("r", encoding="utf-8", errors="ignore") as src, tmp_path.open(
        "w", encoding="utf-8"
    ) as out:
        for raw in src:
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if not isinstance(row, dict):
                continue
            total += 1

            commit = row.get("commit_hash")
            commit_s = commit.strip() if isinstance(commit, str) else ""

            if args.rewrite_docker_image and dockerhub_repo and commit_s:
                desired = f"{dockerhub_repo}:{commit_s}"
                cur = row.get("docker_image")
                cur_s = cur.strip() if isinstance(cur, str) else ""
                if cur_s != desired:
                    row["docker_image"] = desired
                    docker_updated += 1

            if args.require_hub_docker_image:
                cur = row.get("docker_image")
                cur_s = cur.strip() if isinstance(cur, str) else ""
                if not cur_s or not cur_s.startswith(f"{namespace}/"):
                    non_hub += 1

            if commit_s and commit_s in ncb_set:
                ncb_row_by_commit[commit_s] = row

            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    tmp_path.replace(repo_pr_path)

    if args.require_problem_statement and ncb_commits:
        for ch in ncb_commits:
            row = ncb_row_by_commit.get(ch)
            if row is None:
                ncb_missing_rows += 1
                continue
            if _is_blank_problem_statement(row.get("problem_statement")):
                ncb_blank_ps += 1

    ok = True
    if args.require_hub_docker_image and non_hub:
        ok = False
    if args.require_problem_statement and (ncb_missing_rows or ncb_blank_ps):
        ok = False

    print(
        "[finalize]"
        f" repo={repo}"
        f" total_rows={total}"
        f" docker_updated={docker_updated}"
        f" non_hub_docker_image_rows={non_hub}"
        f" new_commit_better_commits={len(ncb_commits)}"
        f" ncb_missing_rows={ncb_missing_rows}"
        f" ncb_blank_problem_statement_rows={ncb_blank_ps}"
        f" path={repo_pr_path}"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
