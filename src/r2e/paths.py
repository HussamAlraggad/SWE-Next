from pathlib import Path
from typing import Iterable

# Root directory for all generated artifacts (per-commit repos,
# datasets, logs, etc.), kept separate from the project sources.
OUTPUT_ROOT = Path("outputs")
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

# Per-commit repositories are cloned here. In the current layout we keep
# repos grouped by upstream name, e.g.:
#   outputs/repos/black/black_<commit_hash>
# Legacy runs may still have flat entries such as:
#   outputs/repos/black_<commit_hash>
REPOS_DIR = OUTPUT_ROOT / "repos"
REPOS_DIR.mkdir(parents=True, exist_ok=True)


def iter_repo_commit_dirs(repo_name: str) -> Iterable[Path]:
    """
    Yield all per-commit repo directories for a given repo_name.

    Supports both the new layout:
        outputs/repos/<repo_name>/<repo_name>_<commit_hash>/
    and the legacy flat layout:
        outputs/repos/<repo_name>_<commit_hash>/
    """
    seen: set[Path] = set()

    # New grouped layout: outputs/repos/<repo>/*
    new_root = REPOS_DIR / repo_name
    if new_root.exists():
        for d in sorted(new_root.iterdir()):
            if d.is_dir():
                resolved = d.resolve()
                seen.add(resolved)
                yield d

    # Legacy flat layout under outputs/repos/
    for d in sorted(REPOS_DIR.glob(f"{repo_name}_*")):
        resolved = d.resolve()
        if resolved in seen:
            continue
        if d.is_dir():
            yield d


# Datasets derived from executions (e.g., JSONL used for training).
REPO_DATASETS_DIR = OUTPUT_ROOT / "repo_datasets"
REPO_DATASETS_DIR.mkdir(parents=True, exist_ok=True)
