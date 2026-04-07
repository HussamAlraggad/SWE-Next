#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import threading
from pathlib import Path

from swenext.commit_models.diff_classes import ParsedCommit
from swenext.repo_analysis import build_syn_issue as bsi
from swenext.repo_analysis.build_syn_issue import build_syn_issue
from swenext.repo_analysis.execution_result_analysis import ExecutionResult
from swenext.repo_analysis.repo_analysis_args import RepoAnalysisTestExtractArgs


def _is_blank(s: str | None) -> bool:
    return not s or not s.strip() or s.strip().upper() == "BLANK"

def _load_dotenv(path: Path) -> None:
    """
    Minimal .env loader (no external dependency).
    Only sets keys that are missing or empty in os.environ.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'").strip('"').replace("\r", "")
        if not k:
            continue
        cur = os.environ.get(k)
        if cur is not None and cur.strip():
            continue
        os.environ[k] = v


def _iter_new_commit_better_hashes(exec_summary_path: Path) -> list[str]:
    commits: list[str] = []
    if not exec_summary_path.is_file() or exec_summary_path.stat().st_size == 0:
        return commits
    for line in exec_summary_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("exec_type") != "NEW_COMMIT_BETTER":
            continue
        ch = o.get("new_commit_hash")
        if isinstance(ch, str) and ch:
            commits.append(ch)
    return list(dict.fromkeys(commits))

def _iter_new_commit_better_hashes_from_repos(repos_dir: Path, repo_key: str) -> list[str]:
    """
    Fallback when exec_summary is missing/stale: classify commits directly from
    per-commit execution_result.json under outputs/repos.
    """
    commits: list[str] = []

    def consider_dir(d: Path) -> None:
        exec_path = d / "execution_result.json"
        if not exec_path.is_file() or exec_path.stat().st_size == 0:
            return
        try:
            er = ExecutionResult(**json.loads(exec_path.read_text(encoding="utf-8")))
        except Exception:
            return
        try:
            et, _ = er.is_good_exec()
        except Exception:
            return
        if et.value == "NEW_COMMIT_BETTER" and isinstance(er.new_commit_hash, str) and er.new_commit_hash:
            commits.append(er.new_commit_hash)

    # New grouped layout: outputs/repos/<repo>/*
    new_root = repos_dir / repo_key
    if new_root.is_dir():
        for d in sorted(new_root.iterdir()):
            if d.is_dir():
                consider_dir(d)

    # Legacy flat layout: outputs/repos/<repo>_*
    for d in sorted(repos_dir.glob(f"{repo_key}_*")):
        if d.is_dir():
            consider_dir(d)

    return list(dict.fromkeys(commits))


def _find_commit_dir(repos_dir: Path, repo_key: str, commit_hash: str) -> Path | None:
    per_repo_root = repos_dir / repo_key
    candidates = [
        per_repo_root / f"{repo_key}_{commit_hash}",
        per_repo_root / commit_hash,
        repos_dir / f"{repo_key}_{commit_hash}",
    ]
    for c in candidates:
        if (c / "execution_result.json").is_file():
            return c
    if per_repo_root.is_dir():
        # Last resort: glob within repo dir (supports naming variants).
        hits = list(per_repo_root.glob(f"*{commit_hash}*"))
        for h in hits:
            if (h / "execution_result.json").is_file():
                return h
    return None


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Generate synthetic GitHub issues for NEW_COMMIT_BETTER commits using an existing exec summary."
    )
    ap.add_argument("--repo-name", required=True, help="Repo key (e.g. ytdlp)")
    ap.add_argument(
        "--exec-summary-path",
        required=True,
        help="Path to outputs/exec_summaries/<repo>_exec_summary.jsonl",
    )
    ap.add_argument(
        "--repos-dir",
        default="outputs/repos",
        help="Root directory for per-commit repos (default: outputs/repos)",
    )
    ap.add_argument(
        "--max-k",
        type=int,
        default=0,
        help="Max number of NEW_COMMIT_BETTER commits to process (0 = no limit)",
    )
    ap.add_argument(
        "--model-name",
        default=os.environ.get("R2EGYM_SYN_ISSUE_MODEL_NAME")
        or os.environ.get("PR_TRAJ_LLM_NAME")
        or "gpt-5-mini",
        help="LLM model name to use for issue generation",
    )
    ap.add_argument(
        "--max-tokens",
        type=int,
        default=int(os.environ.get("R2EGYM_SYN_ISSUE_MAX_TOKENS", "4096")),
        help="Max tokens for issue-generation completion",
    )
    ap.add_argument(
        "--temperature",
        type=float,
        default=float(os.environ.get("R2EGYM_SYN_ISSUE_TEMPERATURE", "0.0")),
        help="Sampling temperature",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Regenerate even if syn_issue.json already has a non-BLANK issue",
    )
    ap.add_argument(
        "--max-parallel",
        type=int,
        default=int(os.environ.get("PR_SYN_ISSUE_MAX_PARALLEL", "10")),
        help="Max parallel LLM calls (default: PR_SYN_ISSUE_MAX_PARALLEL or 10)",
    )
    ap.add_argument(
        "--retries",
        type=int,
        default=int(os.environ.get("PR_SYN_ISSUE_RETRIES", "2")),
        help="Retry LLM call when extracted syn_issue is blank (default: PR_SYN_ISSUE_RETRIES or 2)",
    )
    ap.add_argument(
        "--commit-hash",
        action="append",
        default=[],
        help="Only generate for this commit hash (repeatable). If set, ignores max-k ordering.",
    )
    args = ap.parse_args()

    # Allow running this script outside run_pr_pipeline.zsh by loading .env.
    # Prefer PR_PIPELINE_ENV_PATH (exported by run_pr_pipeline.zsh) when present.
    dotenv_path = (
        os.environ.get("PR_PIPELINE_ENV_PATH")
        or os.environ.get("PR_PIPELINE_ENV_PATH_EFFECTIVE")
        or os.environ.get("R2EGYM_DOTENV_PATH")
        or ".env"
    )
    _load_dotenv(Path(dotenv_path))

    repo_key = str(args.repo_name).strip()
    exec_summary_path = Path(args.exec_summary_path)
    repos_dir = Path(args.repos_dir)

    commit_hashes = _iter_new_commit_better_hashes(exec_summary_path)
    if not commit_hashes:
        # The exec summary may be missing/stale (e.g., pipeline aborted before step 6.5).
        # Fall back to scanning outputs/repos and classifying from execution_result.json.
        print(
            f"[info] No NEW_COMMIT_BETTER commits found in {exec_summary_path}; "
            f"scanning {repos_dir}/{repo_key} for execution_result.json"
        )
        commit_hashes = _iter_new_commit_better_hashes_from_repos(repos_dir, repo_key)

    only_hashes = [h.strip() for h in (args.commit_hash or []) if isinstance(h, str) and h.strip()]
    if only_hashes:
        only_set = set(only_hashes)
        commit_hashes = [h for h in commit_hashes if h in only_set]
    elif args.max_k and args.max_k > 0:
        commit_hashes = commit_hashes[: args.max_k]

    if not commit_hashes:
        print(f"[info] No NEW_COMMIT_BETTER commits found for repo={repo_key}")
        return 0

    # Build minimal args object used by build_syn_issue/LLMCompletions.
    llm_args = RepoAnalysisTestExtractArgs(
        repo_name=repo_key,
        model_name=args.model_name,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
    )

    updated = 0
    skipped = 0
    missing = 0
    failed = 0

    lock = threading.Lock()

    def process_one(ch: str) -> tuple[str, str]:
        nonlocal updated, skipped, missing, failed

        commit_dir = _find_commit_dir(repos_dir, repo_key, ch)
        if commit_dir is None:
            with lock:
                print(f"[warn] missing per-commit dir for {repo_key} {ch}")
                missing += 1
            return ch, "missing"

        syn_path = commit_dir / "syn_issue.json"
        if syn_path.is_file():
            try:
                cur = json.loads(syn_path.read_text(encoding="utf-8"))
            except Exception:
                cur = {}
        else:
            cur = {}

        if not args.force and not _is_blank(cur.get("syn_issue")):
            with lock:
                skipped += 1
            return ch, "skipped"

        try:
            commit = ParsedCommit(
                **json.loads((commit_dir / "parsed_commit.json").read_text(encoding="utf-8"))
            )
            result = ExecutionResult(
                **json.loads((commit_dir / "execution_result.json").read_text(encoding="utf-8"))
            )
        except Exception as e:
            with lock:
                print(f"[warn] failed to load commit/result for {repo_key} {ch}: {e}")
                failed += 1
            return ch, "failed"

        # Prefer reusing any previously-generated prompt if present.
        prompt_override = cur.get("prompt")
        prompt = prompt_override if isinstance(prompt_override, str) and prompt_override.strip() else None
        retries = max(int(args.retries or 0), 0)
        attempt = 0
        model_output = ""
        syn_issue = ""
        while True:
            attempt += 1
            if prompt is not None:
                payload = [{"role": "user", "content": prompt}]
                if not hasattr(bsi, "LLMCompletions"):
                    with lock:
                        print(
                            f"[error] LLMCompletions not available; cannot generate syn issue for {repo_key} {ch}."
                        )
                        failed += 1
                    return ch, "failed"
                model_output = bsi.LLMCompletions.get_llm_completions(llm_args, [payload])[0][0]
                syn_issue = bsi.extract_issue(model_output)
            else:
                prompt, model_output, syn_issue = build_syn_issue(commit, result, llm_args, do_llm=True)

            if not _is_blank(syn_issue) or attempt > retries + 1:
                break
            with lock:
                print(
                    f"[warn] blank syn issue for {repo_key} {ch} (attempt {attempt}/{retries + 1}), retrying..."
                )

        if _is_blank(syn_issue):
            with lock:
                print(f"[warn] generated blank syn issue for {repo_key} {ch}, keeping existing")
                failed += 1
            return ch, "failed"

        syn_path.write_text(
            json.dumps(
                {"model_output": model_output, "syn_issue": syn_issue, "prompt": prompt},
                indent=4,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with lock:
            updated += 1
            print(f"[ok] {repo_key} {ch}: wrote syn_issue.json")
        return ch, "ok"

    max_parallel = int(args.max_parallel or 1)
    if max_parallel <= 1 or len(commit_hashes) <= 1:
        for ch in commit_hashes:
            process_one(ch)
    else:
        print(f"[info] PR_SYN_ISSUE_MAX_PARALLEL={max_parallel}: running syn issue generation in parallel")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_parallel) as ex:
            futures = [ex.submit(process_one, ch) for ch in commit_hashes]
            for fut in concurrent.futures.as_completed(futures):
                # drain exceptions early for visibility
                try:
                    fut.result()
                except Exception as e:
                    with lock:
                        print(f"[warn] syn issue generation task failed: {e}")
                        failed += 1

    print(
        f"[done] repo={repo_key} updated={updated} skipped={skipped} missing={missing} failed={failed} total={len(commit_hashes)}"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
