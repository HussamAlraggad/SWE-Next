#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


def _iter_new_commit_better(exec_summary_path: Path) -> list[str]:
    commits: list[str] = []
    for line in exec_summary_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("exec_type") != "NEW_COMMIT_BETTER":
            continue
        commit = r.get("new_commit_hash")
        if isinstance(commit, str) and commit:
            commits.append(commit)
    seen: set[str] = set()
    out: list[str] = []
    for c in commits:
        if c in seen:
            continue
        seen.add(c)
        out.append(c)
    return out


def _repo_dir_for_commit(repo_name: str, commit_hash: str) -> Path | None:
    new_layout = Path("outputs") / "repos" / repo_name / f"{repo_name}_{commit_hash}"
    if new_layout.is_dir():
        return new_layout
    legacy = Path("outputs") / "repos" / f"{repo_name}_{commit_hash}"
    if legacy.is_dir():
        return legacy
    return None


def _extract_env_profile(dockerfile_text: str) -> str:
    # Supports either:
    #   ENV R2EGYM_ENV_PROFILE=foo_2025Q2
    # or
    #   ENV ... R2EGYM_ENV_PROFILE=foo_2025Q2
    m = re.search(r"\bR2EGYM_ENV_PROFILE=([A-Za-z0-9_.-]+)", dockerfile_text)
    if not m:
        return ""
    return m.group(1).strip()


def _quarter_image_tag(repo_name: str, profile: str) -> str:
    return f"r2egym-{repo_name}-{profile}-quarter-env".lower()


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Build a lightweight PR NEW_COMMIT_BETTER recipe dataset JSONL that stores the "
            "quarter-env Dockerfile (environment recipe) + per-commit metadata, so traj generation "
            "can run without building/pushing per-commit final images."
        )
    )
    ap.add_argument("--repo-name", required=True)
    ap.add_argument(
        "--exec-summary-path",
        default="",
        help="Path to outputs/exec_summaries/<repo>_exec_summary.jsonl (defaults based on repo-name).",
    )
    ap.add_argument(
        "--output-path",
        default="",
        help="Where to write JSONL (default: outputs/repo_datasets/<repo>_pr_new_commit_better_recipes.jsonl).",
    )
    ap.add_argument("--max-k", type=int, default=0, help="Limit commits (0 = no limit).")
    args = ap.parse_args()

    repo_name = args.repo_name
    exec_summary_path = (
        Path(args.exec_summary_path)
        if args.exec_summary_path
        else Path("outputs") / "exec_summaries" / f"{repo_name}_exec_summary.jsonl"
    )
    if not exec_summary_path.is_file():
        raise SystemExit(f"exec summary not found: {exec_summary_path}")

    output_path = (
        Path(args.output_path)
        if args.output_path
        else Path("outputs")
        / "repo_datasets"
        / f"{repo_name}_pr_new_commit_better_recipes.jsonl"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)

    commits = _iter_new_commit_better(exec_summary_path)
    if args.max_k and args.max_k > 0:
        commits = commits[: args.max_k]

    written = 0
    skipped = 0
    failed = 0
    with output_path.open("w", encoding="utf-8") as fp:
        for commit in commits:
            repo_dir = _repo_dir_for_commit(repo_name, commit)
            if repo_dir is None:
                failed += 1
                continue

            parsed_commit_path = repo_dir / "parsed_commit.json"
            expected_path = repo_dir / "expected_test_output.json"
            syn_issue_path = repo_dir / "syn_issue.json"
            dockerfile_path = repo_dir / "Dockerfile"
            execution_result_path = repo_dir / "execution_result.json"
            if (
                not parsed_commit_path.is_file()
                or not expected_path.is_file()
                or not syn_issue_path.is_file()
                or not dockerfile_path.is_file()
                or not execution_result_path.is_file()
            ):
                failed += 1
                continue

            dockerfile_text = dockerfile_path.read_text(encoding="utf-8", errors="ignore")
            profile = _extract_env_profile(dockerfile_text)
            if not profile:
                failed += 1
                continue

            quarter_env_dir = Path("outputs") / "env_docker" / repo_name / profile
            quarter_env_dockerfile_path = quarter_env_dir / "Dockerfile"
            quarter_env_dockerfile = ""
            if quarter_env_dockerfile_path.is_file():
                quarter_env_dockerfile = quarter_env_dockerfile_path.read_text(
                    encoding="utf-8", errors="ignore"
                )

            parsed_commit_content = parsed_commit_path.read_text(encoding="utf-8")
            expected_output_json = expected_path.read_text(encoding="utf-8")
            syn_issue_obj = json.loads(syn_issue_path.read_text(encoding="utf-8"))
            syn_issue = str(syn_issue_obj.get("syn_issue", "") or "")
            if not syn_issue.strip() or syn_issue.strip().upper() == "BLANK":
                skipped += 1
                continue

            # Include minimal test files so DockerRuntime can reconstruct /workspace/r2e_tests
            # inside the quarter-env container. Otherwise `pytest r2e_tests` fails with:
            #   ERROR: file or directory not found: r2e_tests
            try:
                exec_result = json.loads(execution_result_path.read_text(encoding="utf-8"))
            except Exception:
                failed += 1
                continue
            test_file_names = exec_result.get("test_file_names")
            test_file_codes = exec_result.get("test_file_codes")
            test_file_paths = exec_result.get("test_file_paths")
            if (
                not isinstance(test_file_names, list)
                or not isinstance(test_file_codes, list)
                or len(test_file_names) != len(test_file_codes)
                or not all(isinstance(x, str) and x for x in test_file_names)
                or not all(isinstance(x, str) for x in test_file_codes)
            ):
                # Still write the recipe dataset (may be useful for debugging),
                # but note: trajectories will likely fail to run tests unless the
                # repo snapshot already contains r2e_tests.
                test_file_names = []
                test_file_codes = []
                test_file_paths = []
            elif (
                not isinstance(test_file_paths, list)
                or len(test_file_paths) != len(test_file_names)
                or not all(isinstance(x, str) for x in test_file_paths)
            ):
                # Optional field; keep it empty when malformed so downstream
                # runners can fall back to `r2e_tests`.
                test_file_paths = []

            ds = {
                "repo_name": repo_name,
                "commit_hash": commit,
                # Unique identifier for logs/skip logic. The real container image is
                # provided in docker_image_override.
                "docker_image": f"recipe/{repo_name}_quarter_env:{commit}",
                "docker_image_override": _quarter_image_tag(repo_name, profile),
                "repo_path": "/workspace",
                # Tell DockerRuntime to copy the mounted snapshot into /workspace so
                # agent edits don't touch the host filesystem.
                "repo_src_path": "/mnt/repo",
                "repo_copy_on_start": True,
                "repo_copy_timeout": 1200,
                # Local-only: used by the traj generator to mount the snapshot.
                "repo_dir_rel": repo_dir.as_posix(),
                "quarter_env_profile": profile,
                "quarter_env_dockerfile": quarter_env_dockerfile,
                "test_file_names": test_file_names,
                "test_file_codes": test_file_codes,
                "test_file_paths": test_file_paths,
                "parsed_commit_content": parsed_commit_content,
                "expected_output_json": expected_output_json,
                "problem_statement": syn_issue,
            }

            fp.write(json.dumps(ds, ensure_ascii=False) + "\n")
            written += 1

    print(
        json.dumps(
            {
                "repo_name": repo_name,
                "output_path": output_path.as_posix(),
                "commits": len(commits),
                "written": written,
                "skipped": skipped,
                "failed": failed,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
