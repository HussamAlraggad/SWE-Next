import datetime
import json
import os
import re
import subprocess
import time
import warnings
from pathlib import Path
from typing import Any

import fire
import requests
import tqdm

from swenext.commit_models.commit_to_ast import CommitAnalyzer
from swenext.commit_models.parse_diff import CommitParser
from swenext.repo_analysis.constants import UPSTREAM_REPOS_ROOT
from swenext.repo_analysis.repo_analysis_args import RepoAnalysisArgs, RepoName

# Reduce noisy SyntaxWarning spam (e.g., "invalid escape sequence") from
# dynamically parsed upstream sources; these warnings are not actionable
# in this pipeline and otherwise interleave with tqdm progress bars.
warnings.filterwarnings(
    "ignore",
    message="invalid escape sequence",
    category=SyntaxWarning,
)

# Optional verbose-debug flag: when set, we log per-PR parsing/analyse
# failures; otherwise we only track them in the aggregate stats.
PR_DEBUG = bool(os.environ.get("R2EGYM_PR_DEBUG"))

# -------- Test-file prefilter (fast local git name-only diff) --------
# You can override by env if you want to be stricter/looser.
# Example: export PR_TEST_FILE_REGEX='(^|/)tests?/|(^|/)test_.*\.py$|.*_test\.py$'
_DEFAULT_TEST_FILE_REGEX = r"""
(^|/)(tests?|test)(/|_)        # tests/, test_*, /test/
|(^|/)test_.*\.(py|sh|js|ts)$  # test_*.*
|.*_test\.(py|sh|js|ts)$       # *_test.*
|(^|/)(conftest\.py)$          # pytest infra
|(^|/)(pytest\.ini|tox\.ini)$  # test configs
"""
_TEST_FILE_RE = re.compile(
    os.environ.get("PR_TEST_FILE_REGEX", _DEFAULT_TEST_FILE_REGEX),
    re.IGNORECASE | re.VERBOSE,
)


def _path_looks_like_test(path: str) -> bool:
    path = (path or "").strip()
    if not path:
        return False
    return bool(_TEST_FILE_RE.search(path))


# --------------------------------------------------------------------


def _normalize_github_origin(url: str) -> tuple[str, str] | None:
    """
    Normalize common GitHub origin URL formats to (owner, repo).
    Supports:
      - git@github.com:owner/repo(.git)
      - ssh://git@github.com/owner/repo(.git)
      - https://github.com/owner/repo(.git)
      - http://github.com/owner/repo(.git)
    """
    if not url:
        return None
    url = url.strip()
    url = url[:-4] if url.endswith(".git") else url
    url = url.rstrip("/")

    if url.startswith("git@github.com:"):
        slug = url[len("git@github.com:") :]
    elif url.startswith("ssh://git@github.com/"):
        slug = url[len("ssh://git@github.com/") :]
    elif url.startswith("https://github.com/"):
        slug = url[len("https://github.com/") :]
    elif url.startswith("http://github.com/"):
        slug = url[len("http://github.com/") :]
    else:
        return None

    if "/" not in slug:
        return None
    owner, repo = slug.split("/", 1)
    owner, repo = owner.strip(), repo.strip()
    if not owner or not repo:
        return None
    return owner, repo


def _resolve_owner_repo(repo_name: RepoName) -> tuple[str, str] | None:
    """
    Resolve a RepoName to its (owner, repo) GitHub slug.

    Priority:
      1) outputs/upstream_repos/<repo_id>/.swenext_slug  (explicit owner/repo)
      2) git remote.origin.url of outputs/upstream_repos/<repo_id>
      3) fallback: interpret repo_id as owner_repo split on first underscore
    """
    repo_id = repo_name.value

    # 1) Preferred: explicit slug file.
    slug_path = UPSTREAM_REPOS_ROOT / repo_id / ".swenext_slug"
    if slug_path.is_file():
        try:
            slug = slug_path.read_text(encoding="utf-8").strip()
        except Exception:
            slug = ""
        if slug and "/" in slug:
            owner, gh_repo = slug.split("/", 1)
            owner, gh_repo = owner.strip(), gh_repo.strip()
            if owner and gh_repo:
                return owner, gh_repo

    # 2) Next: read origin URL from upstream clone.
    repo_dir = UPSTREAM_REPOS_ROOT / repo_id
    if (repo_dir / ".git").exists():
        try:
            origin_url = subprocess.check_output(
                ["git", "config", "--get", "remote.origin.url"],
                cwd=repo_dir,
            ).decode("utf-8", errors="ignore").strip()
        except Exception:
            origin_url = ""
        norm = _normalize_github_origin(origin_url)
        if norm:
            return norm

    # 3) Fallback: treat repo_id as owner_repo.
    if "_" in repo_id:
        owner, gh_repo = repo_id.split("_", 1)
        owner, gh_repo = owner.strip(), gh_repo.strip()
        if owner and gh_repo:
            return owner, gh_repo

    return None


def _get_repo_pr_total_count(owner: str, repo: str) -> int | None:
    """
    Try to fetch the total number of pull requests for a repository using
    the GitHub GraphQL API. Returns None on failure.
    """
    token = os.environ.get("GHAPI_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        return None

    query = """
    query($owner: String!, $name: String!) {
      repository(owner: $owner, name: $name) {
        pullRequests {
          totalCount
        }
      }
    }
    """
    variables = {"owner": owner, "name": repo}
    headers = {
        "Authorization": f"bearer {token}",
        "Accept": "application/vnd.github+json",
    }

    try:
        resp = requests.post(
            "https://api.github.com/graphql",
            json={"query": query, "variables": variables},
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        repo_data = (payload.get("data") or {}).get("repository")
        if not repo_data:
            return None
        total_count = repo_data.get("pullRequests", {}).get("totalCount")
        if total_count is None:
            return None
        return int(total_count)
    except Exception as exc:
        print(
            f"[store_repo_prs] WARNING: failed to fetch PR totalCount for "
            f"{owner}/{repo}: {exc}"
        )
        return None


def _gh_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GHAPI_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_get_json_with_retry(url: str, timeout: int = 30, max_retries: int = 6) -> Any:
    """
    GitHub GET JSON with basic retry + rate-limit backoff.
    Returns JSON on success; returns [] on hard failure (best-effort).
    """
    headers = _gh_headers()
    backoff = 1.5

    for attempt in range(max_retries):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)

            if resp.status_code in (403, 429):
                remaining = resp.headers.get("X-RateLimit-Remaining", "")
                reset = resp.headers.get("X-RateLimit-Reset", "")
                retry_after = resp.headers.get("Retry-After", "")

                sleep_s = None
                if retry_after.isdigit():
                    sleep_s = int(retry_after) + 1
                elif remaining == "0" and reset.isdigit():
                    sleep_s = max(1, int(reset) - int(time.time()) + 2)

                if sleep_s is None:
                    if PR_DEBUG:
                        print(f"[store_repo_prs] GitHub 403/429 for {url}: {resp.text[:200]}")
                    return []

                time.sleep(min(sleep_s, 60))
                continue

            if resp.status_code >= 500:
                time.sleep(backoff)
                backoff = min(backoff * 1.6, 20)
                continue

            resp.raise_for_status()
            return resp.json()

        except Exception as exc:
            if attempt == max_retries - 1:
                if PR_DEBUG:
                    print(f"[store_repo_prs] ERROR fetching {url}: {exc}")
                return []
            time.sleep(backoff)
            backoff = min(backoff * 1.6, 20)

    return []


def _github_request_pr_list(owner: str, repo: str, state: str, page: int, per_page: int = 100) -> list[dict[str, Any]]:
    url = (
        f"https://api.github.com/repos/{owner}/{repo}/pulls"
        f"?state={state}&per_page={per_page}&page={page}"
    )
    data = _github_get_json_with_retry(url)
    return data if isinstance(data, list) else []


def _git_has_commit(repo_dir: str | os.PathLike[str], sha: str) -> bool:
    try:
        subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False


def _ensure_commit(
    repo_dir: str | os.PathLike[str],
    sha: str | None,
    *,
    fetch_depth: int = 1,
) -> bool:
    """
    Best-effort ensure a commit object exists in the local clone.

    If missing locally, try a minimal fetch by SHA from origin.
    """
    if not sha:
        return False
    if _git_has_commit(repo_dir, sha):
        return True

    if os.environ.get("R2EGYM_PR_FETCH_MISSING_COMMITS", "1").lower() in ("0", "false", "no"):
        return False

    cmd = ["git", "fetch", "--no-tags"]
    if fetch_depth and fetch_depth > 0:
        cmd += ["--depth", str(fetch_depth)]
    cmd += ["origin", sha]
    try:
        subprocess.run(cmd, cwd=repo_dir, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode("utf-8", errors="ignore") if e.stderr else ""
        print(f"[store_repo_prs] git fetch missing commit failed for {sha[:12]}: {stderr}")
        return False

    return _git_has_commit(repo_dir, sha)


def _first_parent_sha(repo_dir: str | os.PathLike[str], sha: str) -> str | None:
    """
    Return the first parent SHA for a commit, or None if it has no parents.
    """
    try:
        parents_raw = subprocess.check_output(
            ["git", "rev-list", "--parents", "-n", "1", sha],
            cwd=repo_dir,
        ).decode("utf-8", errors="replace")
    except Exception:
        return None
    parts = parents_raw.strip().split()
    if len(parts) < 2:
        return None
    return parts[1]


def _parse_merged_at(merged_at: str | None) -> datetime.datetime | None:
    if not merged_at:
        return None
    value = merged_at
    if value.endswith("Z"):
        value = value.replace("Z", "+00:00")
    try:
        return datetime.datetime.fromisoformat(value)
    except ValueError:
        return None


def collect_pr_commits(
    repo_name: RepoName,
    max_prs: int | None = None,
    state: str = "closed",
    require_test_changes: bool = True,  # ✅ default True
):
    repo_analysis_args = RepoAnalysisArgs(repo_name=repo_name)
    slug = _resolve_owner_repo(repo_name)
    if not slug:
        raise ValueError(
            f"No GitHub slug configured for repo {repo_name.value}; "
            "expected .swenext_slug under outputs/upstream_repos/<repo_name> "
            "or a readable upstream origin."
        )
    owner, gh_repo = slug

    # Optional guardrail for huge repos (only if max_prs is None).
    max_total_prs_raw = os.environ.get("PR_MAX_TOTAL_PRS", "10000").strip()
    try:
        max_total_prs = int(max_total_prs_raw)
    except Exception:
        max_total_prs = 10_000

    if max_total_prs > 0 and max_prs is None:
        total_prs = _get_repo_pr_total_count(owner, gh_repo)
        if total_prs is None:
            print(
                f"[store_repo_prs] WARNING: failed to determine pullRequests.totalCount "
                f"for {owner}/{gh_repo}; continuing without large-repo guardrail."
            )
        elif total_prs > max_total_prs:
            print(
                f"[store_repo_prs] Skipping {owner}/{gh_repo}: "
                f"pullRequests.totalCount={total_prs} > {max_total_prs} "
                f"(set PR_MAX_TOTAL_PRS=0 to disable, or set --max_prs to cap)."
            )
            return

    pr_commit_data_dir = repo_analysis_args.pr_commit_data_dir
    pr_commit_data_dir.mkdir(parents=True, exist_ok=True)

    print(f"Collecting PRs for {owner}/{gh_repo}")
    print(f"Writing PR-level commit data to {pr_commit_data_dir}")

    collected: list[dict[str, Any]] = []
    page = 1
    while True:
        page_prs = _github_request_pr_list(owner, gh_repo, state=state, page=page, per_page=100)
        if not page_prs:
            break
        collected.extend(page_prs)
        if max_prs is not None and len(collected) >= max_prs:
            break
        page += 1

    if max_prs is not None:
        collected = collected[:max_prs]

    print(f"Fetched {len(collected)} PR metadata entries from GitHub")

    parser = CommitParser()

    good_prs = 0
    stats: dict[str, int] = {
        "not_merged": 0,
        "missing_shas": 0,
        "missing_base": 0,
        "missing_new_commit": 0,
        "no_local_base": 0,
        "no_local_new_commit": 0,
        "diff_failed": 0,
        "no_commit_date": 0,
        "rename_or_parse_error": 0,
        "patch_mismatch": 0,
        "syntax_error": 0,
        "no_test_change": 0,
        "name_only_diff_failed": 0,
    }

    for pr in tqdm.tqdm(collected, desc="Processing PRs", dynamic_ncols=True, mininterval=0.5):
        merged_at = pr.get("merged_at")
        if not merged_at:
            stats["not_merged"] += 1
            continue

        pr_number = pr.get("number")
        if not isinstance(pr_number, int):
            stats["missing_shas"] += 1
            continue

        base = pr.get("base") or {}
        base_sha = base.get("sha")

        merge_commit_sha = pr.get("merge_commit_sha")

        if not base_sha or not merge_commit_sha:
            stats["missing_shas"] += 1
            if not base_sha:
                stats["missing_base"] += 1
            if not merge_commit_sha:
                stats["missing_new_commit"] += 1
            continue

        # Ensure merge commit exists, then resolve first parent as "old commit".
        if not _ensure_commit(repo_analysis_args.repo_dir, merge_commit_sha, fetch_depth=50):
            stats["no_local_new_commit"] += 1
            continue

        old_commit_sha = _first_parent_sha(repo_analysis_args.repo_dir, merge_commit_sha)
        if not old_commit_sha:
            stats["diff_failed"] += 1
            continue

        if not _ensure_commit(repo_analysis_args.repo_dir, old_commit_sha, fetch_depth=50):
            stats["no_local_base"] += 1
            continue

        # ✅ Early test filter: name-only diff first (very cheap)
        if require_test_changes:
            try:
                name_only = subprocess.check_output(
                    ["git", "diff", "--name-only", old_commit_sha, merge_commit_sha],
                    cwd=repo_analysis_args.repo_dir,
                ).decode("utf-8", errors="replace")
                touched = False
                for line in name_only.splitlines():
                    p = line.strip()
                    if p and _path_looks_like_test(p):
                        touched = True
                        break
                if not touched:
                    stats["no_test_change"] += 1
                    continue
            except Exception as exc:
                stats["name_only_diff_failed"] += 1
                if PR_DEBUG:
                    print(f"[store_repo_prs] name-only diff failed for PR #{pr_number}: {exc}")
                # conservative: do not skip; fall through

        # Heavy diff only after passing prefilter
        try:
            diff_bytes = subprocess.check_output(
                ["git", "diff", "-p", old_commit_sha, merge_commit_sha],
                cwd=repo_analysis_args.repo_dir,
            )
            diff_message = diff_bytes.decode("utf-8", errors="replace")
        except subprocess.CalledProcessError:
            stats["diff_failed"] += 1
            continue

        title = pr.get("title") or ""
        body = pr.get("body") or ""
        commit_message = title.strip()
        if body:
            commit_message = f"{commit_message}\n\n{body.strip()}" if commit_message else body.strip()

        commit_date = _parse_merged_at(merged_at)
        if commit_date is None:
            stats["no_commit_date"] += 1
            continue

        try:
            parsed_diff = parser.parse_commit(
                old_commit_sha,
                merge_commit_sha,
                diff_message,
                commit_message,
                commit_date,
                repo_location=repo_analysis_args.repo_dir,
            )
        except Exception as e:
            if "usually means file was renamed" in str(e):
                stats["rename_or_parse_error"] += 1
                continue
            if PR_DEBUG:
                print(f"Error parsing PR #{pr_number}: {e}")
            stats["rename_or_parse_error"] += 1
            continue

        try:
            assert parsed_diff.get_patch(only_python=False).strip() == diff_message.strip()
        except AssertionError:
            print(f"Patch mismatch in PR #{pr_number}")
            with open("parsed_patch_pr.patch", "w", encoding="utf-8") as f:
                f.write(parsed_diff.get_patch())
            with open("original_patch_pr.patch", "w", encoding="utf-8") as f:
                f.write(diff_message)
            stats["patch_mismatch"] += 1
            continue

        # Safety net: keep only PRs that modify at least one test file (parser view)
        if require_test_changes:
            has_test_change = any(getattr(fd, "is_test_file", False) for fd in parsed_diff.file_diffs)
            if not has_test_change:
                stats["no_test_change"] += 1
                continue

        try:
            CommitAnalyzer(parsed_diff).analyze_commit(False)
        except SyntaxError:
            stats["syntax_error"] += 1
            continue
        except Exception as e:
            if PR_DEBUG:
                print(f"Error analyzing PR #{pr_number}: {e}")

        metadata = parsed_diff.metadata
        metadata["pr_number"] = pr.get("number")
        metadata["pr_url"] = pr.get("html_url")
        metadata["pr_state"] = pr.get("state")
        metadata["pr_merged_at"] = merged_at
        user = pr.get("user") or {}
        metadata["pr_author"] = user.get("login")

        out_path = pr_commit_data_dir / f"{parsed_diff.new_commit_hash}.json"
        with out_path.open("w", encoding="utf-8") as f:
            f.write(parsed_diff.model_dump_json(indent=4))

        good_prs += 1

    print(f"Collected {good_prs} PR-level diffs.")
    print("Filter statistics:", json.dumps(stats, indent=2, ensure_ascii=False))


def main(
    repo_name: str,
    max_prs: int | None = None,
    state: str = "closed",
    require_test_changes: bool = True,  # ✅ default True
):
    repo_enum = RepoName(repo_name)
    collect_pr_commits(
        repo_enum,
        max_prs=max_prs,
        state=state,
        require_test_changes=require_test_changes,
    )


if __name__ == "__main__":
    fire.Fire(main)
