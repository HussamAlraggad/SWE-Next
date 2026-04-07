import fire
from pathlib import Path

from swenext.repo_analysis.build_black_dataset import build_black_dataset
from swenext.repo_analysis.constants import LOCAL_PR_COMMIT_DATA_ROOT
from r2e.paths import REPOS_DIR, REPO_DATASETS_DIR


def main(
    repo_name: str = "black",
    commit_data_dir: str | None = None,
    repos_dir: str | None = None,
    output_path: str | None = None,
    swebench_format: bool = True,
    write_metadata_sidecar: bool = False,
):
    commit_data_dir = (
        commit_data_dir
        if commit_data_dir is not None
        else str(LOCAL_PR_COMMIT_DATA_ROOT / repo_name)
    )
    repos_dir = repos_dir if repos_dir is not None else str(REPOS_DIR)
    output_path = (
        output_path
        if output_path is not None
        else str(REPO_DATASETS_DIR / f"{repo_name}_pr.jsonl")
    )

    build_black_dataset(
        repo_name=repo_name,
        commit_data_dir=commit_data_dir,
        repos_dir=repos_dir,
        output_path=output_path,
        swebench_format=swebench_format,
        write_metadata_sidecar=write_metadata_sidecar,
    )


if __name__ == "__main__":
    fire.Fire(main)
