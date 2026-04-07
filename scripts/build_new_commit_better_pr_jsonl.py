#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def _iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                yield obj


def _load_new_commit_better_hashes(exec_summary_path: Path) -> set[str]:
    hashes: set[str] = set()
    if not exec_summary_path.is_file() or exec_summary_path.stat().st_size == 0:
        return hashes
    for obj in _iter_jsonl(exec_summary_path):
        if obj.get("exec_type") != "NEW_COMMIT_BETTER":
            continue
        for key in ("new_commit_hash", "commit_hash", "pr_commit_hash"):
            v = obj.get(key)
            if isinstance(v, str) and v:
                hashes.add(v)
    return hashes


_ENV_PROFILE_RE = re.compile(r"R2EGYM_ENV_PROFILE(?:\s*=\s*|\s+)([^\s\\\"]+)")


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


def _is_blank(s: str | None) -> bool:
    return not s or not s.strip() or s.strip().upper() == "BLANK"


def _infer_test_file_paths_from_test_patch(test_patch: object) -> list[str]:
    """
    Recover repo-relative test file paths from a SWE-bench-style `test_patch`.

    Older datasets may not serialize `test_file_paths` inside execution_result_content.
    This keeps the monolithic dataset portable for trajectory generation.
    """
    if not isinstance(test_patch, str) or not test_patch.strip():
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"^diff --git a/(.*?) b/(.*?)\s*$", test_patch, flags=re.M):
        b = (m.group(2) or "").strip()
        if not b or b == "/dev/null":
            continue
        b = b.replace("\\\\", "/").lstrip("./")
        if b.startswith("/"):
            b = b[1:]
        if not b or ".." in b.split("/"):
            continue
        if b not in seen:
            seen.add(b)
            out.append(b)
    if out:
        return out
    for m in re.finditer(r"^\+\+\+\s+b/(.*?)\s*$", test_patch, flags=re.M):
        b = (m.group(1) or "").strip()
        if not b or b == "/dev/null":
            continue
        b = b.replace("\\\\", "/").lstrip("./")
        if b.startswith("/"):
            b = b[1:]
        if not b or ".." in b.split("/"):
            continue
        if b not in seen:
            seen.add(b)
            out.append(b)
    return out


def _ensure_exec_content_has_test_file_paths(row: dict[str, Any]) -> None:
    ec = row.get("execution_result_content")
    if not isinstance(ec, str) or not ec.strip():
        return
    try:
        exec_obj = json.loads(ec)
    except Exception:
        return
    if not isinstance(exec_obj, dict):
        return

    cur = exec_obj.get("test_file_paths")
    if isinstance(cur, list) and any(isinstance(x, str) and x.strip() for x in cur):
        return

    inferred = _infer_test_file_paths_from_test_patch(row.get("test_patch") or "")
    if not inferred:
        return

    names = exec_obj.get("test_file_names") or []
    if isinstance(names, list) and names:
        inferred = inferred[: len(names)]
        if len(inferred) < len(names):
            inferred.extend([""] * (len(names) - len(inferred)))

    exec_obj["test_file_paths"] = inferred
    row["execution_result_content"] = json.dumps(exec_obj, ensure_ascii=False, separators=(",", ":"))


def _find_syn_issue(repo_key: str, commit_hash: str) -> str | None:
    """
    Best-effort: read outputs/repos/<repo>/<repo>_<commit>/syn_issue.json (or legacy layout)
    and return its syn_issue string.
    """
    if not repo_key or not commit_hash:
        return None
    base = Path("outputs") / "repos"
    candidates = [
        base / repo_key / f"{repo_key}_{commit_hash}" / "syn_issue.json",
        base / repo_key / commit_hash / "syn_issue.json",
        base / f"{repo_key}_{commit_hash}" / "syn_issue.json",
    ]
    for c in candidates:
        if not c.is_file():
            continue
        try:
            obj = json.loads(c.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        v = obj.get("syn_issue")
        if isinstance(v, str) and not _is_blank(v):
            return v
    return None

def _insert_after_key(
    row: dict[str, Any],
    after_key: str,
    key: str,
    value: Any,
) -> dict[str, Any]:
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


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None


def _parse_iso_dt(s: str) -> datetime:
    s = (s or "").strip()
    if not s:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Merge all outputs/repo_datasets/*_pr.jsonl rows whose commit is marked "
            "NEW_COMMIT_BETTER in outputs/exec_summaries/*_exec_summary.jsonl."
        )
    )
    ap.add_argument(
        "--repo-datasets-dir",
        type=Path,
        default=Path("outputs/repo_datasets"),
        help="Directory containing *_pr.jsonl files (default: outputs/repo_datasets)",
    )
    ap.add_argument(
        "--exec-summaries-dir",
        type=Path,
        default=Path("outputs/exec_summaries"),
        help="Directory containing *_exec_summary.jsonl files (default: outputs/exec_summaries)",
    )
    ap.add_argument(
        "--output-path",
        type=Path,
        default=Path("outputs/all_new_commit_better_pr.jsonl"),
        help="Output JSONL path (default: outputs/all_new_commit_better_pr.jsonl)",
    )
    ap.add_argument(
        "--env-docker-dir",
        type=Path,
        default=Path("outputs/env_docker"),
        help="Directory containing env dockerfiles (default: outputs/env_docker)",
    )
    ap.add_argument(
        "--inline-meta",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Inline sidecar meta/*.json fields (parsed_commit_content, expected_output_json, "
            "execution_result_content) into the output rows (default: true)."
        ),
    )
    ap.add_argument(
        "--compute-parsed-commit-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "If parsed_commit_content is still missing after inlining meta, compute it from "
            "patch+test_patch using CommitParser(repo_location=None) (default: true)."
        ),
    )
    args = ap.parse_args()

    repo_datasets_dir: Path = args.repo_datasets_dir
    exec_summaries_dir: Path = args.exec_summaries_dir
    output_path: Path = args.output_path
    env_docker_dir: Path = args.env_docker_dir

    pr_files = sorted(repo_datasets_dir.glob("*_pr.jsonl"))
    if not pr_files:
        raise SystemExit(f"[error] no *_pr.jsonl found under {repo_datasets_dir}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")

    total_rows = 0
    kept_rows = 0
    repos_with_any_kept = 0
    repos_missing_exec_summary = 0

    env_profile_dockerfile_cache: dict[tuple[str, str], str | None] = {}
    # Best-effort parser for when meta files aren't available but patches are.
    commit_parser = None
    if args.compute_parsed_commit_fallback:
        try:
            from swenext.commit_models.parse_diff import CommitParser

            commit_parser = CommitParser()
        except Exception:
            commit_parser = None

    with tmp_path.open("w", encoding="utf-8") as out:
        for pr_path in pr_files:
            repo_key = pr_path.name[: -len("_pr.jsonl")]
            exec_summary_path = exec_summaries_dir / f"{repo_key}_exec_summary.jsonl"
            new_commit_better_hashes = _load_new_commit_better_hashes(exec_summary_path)
            if not new_commit_better_hashes:
                if not exec_summary_path.is_file():
                    repos_missing_exec_summary += 1
                continue

            repo_kept = 0
            for row in _iter_jsonl(pr_path):
                total_rows += 1
                commit_hash = row.get("commit_hash")
                if not isinstance(commit_hash, str) or not commit_hash:
                    continue
                if commit_hash not in new_commit_better_hashes:
                    continue
                row["repo_key"] = repo_key
                row["exec_type"] = "NEW_COMMIT_BETTER"

                if args.inline_meta:
                    mp = row.get("metadata_path")
                    if isinstance(mp, str) and mp:
                        meta_path = repo_datasets_dir / mp
                        if meta_path.is_file():
                            meta = _read_json(meta_path)
                        else:
                            meta = None
                        if isinstance(meta, dict):
                            for k in ("parsed_commit_content", "expected_output_json", "execution_result_content"):
                                v = meta.get(k)
                                if k in row and row.get(k):
                                    continue
                                if isinstance(v, str) and v:
                                    row[k] = v

                if args.compute_parsed_commit_fallback and commit_parser is not None:
                    cur = row.get("parsed_commit_content")
                    if not (isinstance(cur, str) and cur.strip()):
                        base_commit = row.get("base_commit") or row.get("environment_setup_commit") or ""
                        patch = row.get("patch") or ""
                        test_patch = row.get("test_patch") or ""
                        if isinstance(patch, str) and isinstance(test_patch, str):
                            diff_text = (patch + "\n" + test_patch).strip()
                            if diff_text:
                                commit_dt = _parse_iso_dt(str(row.get("created_at") or ""))
                                try:
                                    pc = commit_parser.parse_commit(
                                        str(base_commit or ""),
                                        str(commit_hash or ""),
                                        diff_text,
                                        commit_message="",
                                        commit_date=commit_dt,
                                        repo_location=None,
                                    )
                                    row["parsed_commit_content"] = pc.model_dump_json()
                                except Exception:
                                    pass

                # Best-effort backfill: if problem_statement is blank but syn_issue.json exists
                # (generated post-hoc), copy it in so the monolithic dataset is usable.
                ps = row.get("problem_statement")
                if _is_blank(ps if isinstance(ps, str) else None):
                    syn = _find_syn_issue(repo_key, str(commit_hash))
                    if syn:
                        row["problem_statement"] = syn

                # Keep trajectory generation portable: ensure execution_result_content includes
                # `test_file_paths` (backfill from test_patch when missing).
                _ensure_exec_content_has_test_file_paths(row)

                # Keep the monolithic dataset self-contained: if we inlined meta, the
                # metadata_path indirection is not useful to downstream users.
                if args.inline_meta:
                    row.pop("metadata_path", None)

                # Drop internal env_profile fields if present; we only release the
                # portable `dockerfile` field as the environment spec.
                for k in (
                    "env_profile_dockerfile",
                    "env_profile",
                    "env_profile_pip_installs",
                    "env_profile_python_base_image",
                ):
                    row.pop(k, None)

                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                kept_rows += 1
                repo_kept += 1

            if repo_kept:
                repos_with_any_kept += 1

    tmp_path.replace(output_path)

    print(
        "[ok]"
        f" pr_files={len(pr_files)}"
        f" total_rows_scanned={total_rows}"
        f" kept_rows={kept_rows}"
        f" repos_with_any_kept={repos_with_any_kept}"
        f" repos_missing_exec_summary={repos_missing_exec_summary}"
        f" output={output_path}"
    )


if __name__ == "__main__":
    main()
