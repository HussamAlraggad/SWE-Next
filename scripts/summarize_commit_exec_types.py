import argparse
import json
from pathlib import Path
from typing import Iterable

from r2e.paths import iter_repo_commit_dirs
from swenext.repo_analysis.execution_result_analysis import (
    ExecutionResult,
    CommitExecutionType,
)


def iter_execution_results(repo_name: str) -> Iterable[ExecutionResult]:
    """
    Yield ExecutionResult objects for all cloned PR repos of the given repo
    that have an execution_result.json file under outputs/repos/.
    """
    for repo_dir in iter_repo_commit_dirs(repo_name):
        exec_file = repo_dir / "execution_result.json"
        if not exec_file.exists():
            continue
        try:
            data = json.loads(exec_file.read_text())
            yield ExecutionResult(**data)
        except Exception:
            # Skip malformed or partially written results
            continue


def summarize_repo(repo_name: str, output_dir: Path) -> Path:
    """
    Summarize CommitExecutionType for all available ExecutionResult entries
    of a given repo and write them to a JSONL file.

    Each row has:
      - repo_name
      - new_commit_hash
      - exec_type (CommitExecutionType value)
      - setup_res_code
      - new_commit_res_code
      - old_commit_res_code
      - num_old_tests
      - num_new_tests
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"{repo_name}_exec_summary.jsonl"

    with out_path.open("w", encoding="utf-8") as outf:
        for er in iter_execution_results(repo_name):
            exec_type, _ = er.is_good_exec()

            old_map = {}
            new_map = {}
            try:
                old_map = er.old_commit_log_parse
            except Exception:
                pass
            try:
                new_map = er.new_commit_log_parse
            except Exception:
                pass

            row = {
                "repo_name": er.repo_name,
                "new_commit_hash": er.new_commit_hash,
                "exec_type": exec_type.value,
                "setup_res_code": er.setup_res_code,
                "new_commit_res_code": er.new_commit_res_code,
                "old_commit_res_code": er.old_commit_res_code,
                "num_old_tests": len(old_map),
                "num_new_tests": len(new_map),
            }
            outf.write(json.dumps(row, ensure_ascii=False))
            outf.write("\n")

    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Summarize CommitExecutionType for all PR commits of one or more repos "
            "based on execution_result.json files under outputs/repos/."
        )
    )
    parser.add_argument(
        "--repo_name",
        type=str,
        default=None,
        help=(
            "Single repo name to summarize (e.g., black, ytdlp). "
            "If omitted, summarizes all known PR repos."
        ),
    )
    parser.add_argument(
        "--output_dir",
        type=str,
        default="outputs/exec_summaries",
        help="Directory to write per-repo JSONL summaries.",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)

    if args.repo_name is not None:
        path = summarize_repo(args.repo_name, output_dir)
        print(f"Wrote summary for {args.repo_name} to {path}")
        return

    # Default: summarize the main PR repos we work with.
    default_repos = [
        "black",
        "awesomepython",
        "ytdlp",
        "fastapi",
        "whisper",
        "manim",
        "tfmodels",
        "flask",
        "localstack",
        "youget",
    ]
    for repo in default_repos:
        path = summarize_repo(repo, output_dir)
        print(f"Wrote summary for {repo} to {path}")


if __name__ == "__main__":
    main()
