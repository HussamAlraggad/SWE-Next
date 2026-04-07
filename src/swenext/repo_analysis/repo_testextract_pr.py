import os
from pathlib import Path

import fire

from swenext.repo_analysis.repo_testextract import main as commit_main
from swenext.repo_analysis.repo_analysis_args import PRRepoAnalysisTestExtractArgs
from swenext.repo_analysis.generate_env_profiles import generate_env_profiles_for_repo


def main():
    args: PRRepoAnalysisTestExtractArgs = fire.Fire(PRRepoAnalysisTestExtractArgs)
    # First, best-effort generate per-quarter environment profiles for
    # this repository based purely on its requirements and commit
    # metadata so that the main pipeline can immediately benefit from
    # improved env settings.
    #
    # Env profiles are consumed automatically by the test pipeline (setup_venv)
    # when present. Profile generation itself can be expensive (LLM calls), so:
    # - by default we only generate when the env profile JSON is missing/empty
    # - you can force skipping generation via:
    #     R2EGYM_SKIP_ENV_PROFILE_GENERATION=1
    # - you can force regeneration by deleting the JSON or setting:
    #     PR_REBUILD_ENV_PROFILES=1 (handled by run_pr_pipeline.zsh)
    raw_skip = (os.environ.get("R2EGYM_SKIP_ENV_PROFILE_GENERATION") or "").strip().lower()
    skip_generation = raw_skip in ("1", "true", "yes", "y")

    # args.repo_name may be a RepoName enum or a plain string (dynamic repos).
    # Always use the normalized repo_id for filesystem paths.
    repo_id = args.repo_id
    env_profile_path = Path("outputs") / "env_profiles" / f"{repo_id}_env_profiles.json"
    should_generate = (
        (not skip_generation)
        and (not env_profile_path.is_file() or env_profile_path.stat().st_size == 0)
    )
    if should_generate:
        try:
            generate_env_profiles_for_repo(RepoName(repo_id))
        except Exception:
            # Profile generation is best-effort and should never cause the
            # main PR extraction pipeline to fail.
            pass

    # Then run the PR pipeline once; setup_venv will consume any
    # generated env profiles and fall back to install.sh +
    # detect_repo_dependencies when profiles are unavailable or the
    # LLM is not configured.
    commit_main(args)


if __name__ == "__main__":
    main()
