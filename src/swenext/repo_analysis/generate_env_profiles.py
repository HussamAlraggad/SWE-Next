import json
import os
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict

import requests

from swenext.commit_models.diff_classes import ParsedCommit
from swenext.repo_analysis.env_profile import (
    get_quarter_env_profile,
    detect_repo_dependencies,
)
from swenext.repo_analysis.load_repo_commits import load_commits
from swenext.repo_analysis.repo_analysis_args import (
    PRRepoAnalysisTestExtractArgs,
    RepoName,
)
from swenext.repo_analysis.llm_env_helper import infer_pytest_spec_for_repo


def _load_dotenv(path: Path) -> None:
    """
    Minimal .env loader (no external dependency).
    Supports both `KEY=VALUE` and `export KEY=VALUE` lines.
    Only sets keys that are not already present in os.environ.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'").strip('"')
        if not k or k in os.environ:
            continue
        os.environ[k] = v


def _load_commits(repo_name: RepoName) -> list[ParsedCommit]:
    args = PRRepoAnalysisTestExtractArgs(repo_name=repo_name)
    commits = load_commits(args)
    commits = sorted(commits, key=lambda c: c.commit_date)
    return commits


def _pick_quarter_representatives(
    repo_name: RepoName, commits: list[ParsedCommit]
) -> dict[str, ParsedCommit]:
    """
    For each quarter, pick one representative commit. We only need the
    commit metadata (hash, date) as context for the LLM; the actual
    environment inference is driven by the repository's requirements.
    """
    reps: "OrderedDict[str, ParsedCommit]" = OrderedDict()
    for commit in commits:
        profile = get_quarter_env_profile(repo_name.value, commit.commit_date)
        if profile in reps:
            continue
        reps[profile] = commit
    return reps


def _trim(text: str, limit: int = 4000) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n\n...TRUNCATED...\n\n" + text[-half:]


def _parse_python_version(value: str) -> tuple[int, int] | None:
    m = re.match(r"^(\d+)\.(\d+)$", value.strip())
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2))
    except Exception:
        return None


def _normalize_python_base_image(raw: str | None, *, min_version: str) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None

    if text.startswith("python:"):
        tag = text[len("python:") :]
    else:
        tag = text

    tag_no_digest, _, digest = tag.partition("@")
    m = re.match(r"^(\d+\.\d+)(.*)$", tag_no_digest.strip())
    if not m:
        return None

    version = m.group(1)
    suffix = m.group(2) or "-slim"
    if suffix and not suffix.startswith("-"):
        suffix = "-" + suffix

    parsed = _parse_python_version(version)
    min_parsed = _parse_python_version(min_version)
    if parsed and min_parsed and parsed < min_parsed:
        version = f"{min_parsed[0]}.{min_parsed[1]}"

    normalized = f"python:{version}{suffix}"
    if digest:
        normalized = f"{normalized}@{digest}"
    return normalized


def _call_env_llm(
    repo_name: RepoName,
    profile: str,
    commit: ParsedCommit,
    requirements_blob: str,
    build_log: str | None = None,
) -> Dict[str, Any]:
    """
    Ask an external LLM (Anthropic-style API) to propose an environment
    configuration for a given quarter profile based on a representative
    commit's test requirements and pytest logs.
    """
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get(
        "ANTHROPIC_API_KEY"
    )
    if not token:
        return {}

    base_url = os.environ.get(
        "ANTHROPIC_BASE_URL", "https://api.anthropic.com"
    ).rstrip("/")
    model = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-5-20250929")

    base_image = os.environ.get("R2EGYM_DOCKER_BASE_IMAGE", "python:3.11-slim")
    min_python = (os.environ.get("R2EGYM_MIN_PYTHON_VERSION") or "3.10").strip() or "3.10"

    system_prompt = (
        "You are an expert Python packaging and test-environment engineer. "
        "You are given information about a repository, a specific commit, "
        "and its test requirements. "
        "Your job is to propose a minimal, robust environment configuration "
        "for this time period (quarter), focusing on pip packages and "
        "version pins and a Python base image that will allow pytest-based "
        "tests to run and collect properly for similar commits in this period."
    )

    docker_env_info = f"""
Docker test environment:
- Base image: {base_image}
- Minimum supported Python: {min_python}
- System packages preinstalled: git, build-essential, curl
- A shared virtualenv is created at /env/.venv
- We always install: pytest, pytest-xdist
- Then we install your extra_pip_installs into /env/.venv using:
    python -m pip install --no-cache-dir --ignore-installed <extra_pip_installs...>
- The repository under test is mounted at /workspace at runtime; it is NOT present under /env.
- The image does NOT include Rust/Cargo or other heavy build toolchains unless required by the base image.
"""

    build_log_snippet = ""
    if build_log:
        build_log_snippet = _trim(build_log, 2000)

    user_prompt = f"""
Repository: {repo_name.value}
Quarter profile: {profile}
Representative commit hash: {commit.new_commit_hash}
Commit date: {commit.commit_date.isoformat()}

=== Docker environment constraints ===
{docker_env_info}

=== Candidate requirements / pip specifiers ===
{requirements_blob or '(none)'}

"""

    if build_log_snippet:
        user_prompt += f"""
=== Recent Docker build or pip error log (trimmed) ===
{build_log_snippet}
"""

    user_prompt += """
Requirements:
- Output a JSON object with at least this field:
    "pip_installs": [
        "package_or_constraint1",
        "package_or_constraint2",
        ...
    ]
- You MUST include:
    "python_base_image": "python:3.10-slim"
  (If unsure, use the provided base image or the minimum supported Python.)
- The list MUST be directly pip-installable in a shared quarter-env image that does NOT contain the repo source.
  So do NOT include repo-local specifiers like ".", "-e .", ".[test]" or paths/URLs that assume local files exist.
- Prefer robust, minimal constraints:
    - If pytest/pytest-xdist versions look incompatible, pin explicit versions.
    - If additional plugins or core libraries are clearly missing, add them.
- Choose a Python version that satisfies package requirements (e.g., Requires-Python).
- Do NOT include explanations or comments in the JSON.
- Do NOT include commands like 'pip install'; only specifier strings.
- (Optional) You may also include "extra_pip_installs": [...] if you want to explicitly express a delta,
  but "pip_installs" is the primary output and should be complete.
"""

    payload = {
        "model": model,
        "max_tokens": int(os.environ.get("CLAUDE_MAX_TOKENS", "512")),
        "temperature": float(os.environ.get("CLAUDE_TEMPERATURE", "0")),
        "system": system_prompt,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": user_prompt}],
            },
        ],
    }
    headers = {
        "x-api-key": token,
        "anthropic-version": os.environ.get("ANTHROPIC_VERSION", "2023-06-01"),
        "content-type": "application/json",
    }

    try:
        resp = requests.post(
            f"{base_url}/v1/messages", headers=headers, json=payload, timeout=120
        )
    except Exception:
        return {}

    if resp.status_code >= 400:
        return {}

    try:
        data = resp.json()
    except Exception:
        return {}

    contents = data.get("content") or []
    text_parts: list[str] = []
    for block in contents:
        if isinstance(block, dict) and block.get("type") == "text":
            text_parts.append(block.get("text", ""))
    full_text = "\n".join(text_parts).strip()
    if not full_text:
        return {}

    try:
        obj = json.loads(full_text)
    except Exception:
        start = full_text.find("{")
        end = full_text.rfind("}")
        if start == -1 or end == -1 or start >= end:
            return {}
        try:
            obj = json.loads(full_text[start : end + 1])
        except Exception:
            return {}

    if not isinstance(obj, dict):
        return {}

    pip_installs = obj.get("pip_installs", [])
    if not isinstance(pip_installs, list):
        pip_installs = []

    extra = obj.get("extra_pip_installs", [])
    if not isinstance(extra, list):
        extra = []

    cleaned_pip: list[str] = []
    for item in pip_installs:
        if isinstance(item, str) and item.strip():
            cleaned_pip.append(item.strip())

    cleaned_extra: list[str] = []
    for item in extra:
        if isinstance(item, str) and item.strip():
            cleaned_extra.append(item.strip())

    out: dict[str, Any] = {}
    if cleaned_pip:
        out["pip_installs"] = cleaned_pip
    if cleaned_extra:
        out["extra_pip_installs"] = cleaned_extra
    python_base_image = obj.get("python_base_image")
    if isinstance(python_base_image, str) and python_base_image.strip():
        out["python_base_image"] = python_base_image.strip()
    python_version = obj.get("python_version")
    if isinstance(python_version, str) and python_version.strip():
        out["python_version"] = python_version.strip()
    return out


def generate_env_profiles_for_repo(repo_name: RepoName) -> bool:
    """
    Generate or refresh per-quarter environment profiles for a repository
    based on an existing run of the PR pipeline.

    For each quarter, we pick a representative commit, feed the
    repository's requirements (pip specifiers) to an LLM, and store the
    suggested extra pip packages under:

        outputs/env_profiles/{repo_name}_env_profiles.json

    The main test pipeline then consumes these profiles via
    load_env_profile_extra_pip_installs().
    """
    # Allow running this helper standalone (outside run_pr_pipeline.zsh) by
    # loading local .env into the current process environment.
    _load_dotenv(Path(".env"))

    token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")

    commits = _load_commits(repo_name)
    if not commits:
        print(f"[generate_env_profiles] No commits found for {repo_name.value}.")
        return False

    reps = _pick_quarter_representatives(repo_name, commits)
    if not reps:
        print(
            f"[generate_env_profiles] No quarter representatives found for {repo_name.value}."
        )
        return False

    # Optional: limit the number of env profiles generated to keep runs
    # tractable for large repos (e.g., smoke tests).
    only_profiles = (os.environ.get("R2EGYM_ENV_PROFILE_ONLY") or "").strip()
    if only_profiles:
        wanted = [s.strip() for s in only_profiles.split(",") if s.strip()]
        filtered: "OrderedDict[str, ParsedCommit]" = OrderedDict()
        for p in wanted:
            if p in reps:
                filtered[p] = reps[p]
        reps = filtered
    else:
        try:
            max_profiles = int(os.environ.get("R2EGYM_ENV_PROFILE_MAX_PROFILES", "0"))
        except Exception:
            max_profiles = 0
        if max_profiles > 0 and len(reps) > max_profiles:
            # reps is chronological (oldest -> newest); keep the most recent K.
            reps = OrderedDict(list(reps.items())[-max_profiles:])

    # Derive a requirements blob from the upstream repository directory
    # using our heuristic dependency detector. This is intentionally
    # static per repo; the LLM can still differentiate by quarter based
    # on commit metadata if needed.
    args = PRRepoAnalysisTestExtractArgs(repo_name=repo_name)
    repo_dir = args.repo_dir
    try:
        tokens = detect_repo_dependencies(repo_dir)
    except Exception:
        tokens = []
    requirements_blob = "\n".join(tokens)

    out_dir = Path("outputs/env_profiles")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{repo_name.value}_env_profiles.json"

    env_profiles: Dict[str, Dict[str, Any]] = {}

    if not token:
        # No LLM configured: still write per-quarter profiles using the
        # heuristic detector so downstream quarter-env images can be built.
        safe_tokens = [t for t in tokens if isinstance(t, str) and t.strip() and not t.strip().startswith(".")]
        if reps:
            for profile in reps.keys():
                env_profiles[profile] = {"pip_installs": safe_tokens, "extra_pip_installs": []}
        else:
            default_profile = f"{repo_name.value}_default"
            env_profiles[default_profile] = {"pip_installs": safe_tokens, "extra_pip_installs": []}

        out_path.write_text(json.dumps(env_profiles, indent=2), encoding="utf-8")
        print(
            f"[generate_env_profiles] Missing ANTHROPIC_AUTH_TOKEN/ANTHROPIC_API_KEY; "
            f"wrote minimal default profile to {out_path}"
        )
        return False

    for profile, commit in reps.items():
        print(
            f"[generate_env_profiles] Profiling {profile} using commit {commit.new_commit_hash}"
        )
        cfg = _call_env_llm(
            repo_name,
            profile,
            commit,
            _trim(requirements_blob, 4000),
        )
        if not isinstance(cfg, dict):
            cfg = {}

        # Always ensure we have a usable pip_installs list; fall back to the
        # heuristic detector if the LLM omits it.
        pip_installs = cfg.get("pip_installs")
        if not isinstance(pip_installs, list):
            pip_installs = []
        cleaned_pip: list[str] = []
        for item in pip_installs:
            if not isinstance(item, str):
                continue
            s = item.strip()
            if not s or s.startswith("."):
                continue
            cleaned_pip.append(s)
        if not cleaned_pip:
            cleaned_pip = [t for t in tokens if isinstance(t, str) and t.strip() and not t.strip().startswith(".")]
        cfg["pip_installs"] = cleaned_pip

        min_python = (os.environ.get("R2EGYM_MIN_PYTHON_VERSION") or "3.10").strip() or "3.10"
        base_image_default = os.environ.get("R2EGYM_DOCKER_BASE_IMAGE", "python:3.11-slim")
        raw_python = None
        if isinstance(cfg.get("python_base_image"), str):
            raw_python = cfg.get("python_base_image")
        elif isinstance(cfg.get("python_version"), str):
            raw_python = cfg.get("python_version")
        normalized_python = _normalize_python_base_image(raw_python, min_version=min_python)
        if not normalized_python:
            normalized_python = _normalize_python_base_image(base_image_default, min_version=min_python)
        if normalized_python:
            cfg["python_base_image"] = normalized_python
        else:
            cfg.pop("python_base_image", None)
        cfg.pop("python_version", None)

        # For the pytest repository, additionally infer a suitable pytest
        # version constraint per profile using a small candidate set and
        # a date-aware fallback when LLM inference is unavailable.
        if repo_name.value == "pytest":
            pip_list = cfg.get("pip_installs") or []
            candidate_specs = [
                "pytest<4",
                "pytest>=4,<5",
                "pytest>=5,<7",
                "pytest>=7,<8",
            ]
            spec = infer_pytest_spec_for_repo(
                repo_dir,
                commit.commit_date,
                candidate_specs,
            )
            if not spec:
                year = commit.commit_date.year
                if year <= 2017:
                    spec = "pytest<4"
                elif year <= 2019:
                    spec = "pytest>=4,<5"
                elif year <= 2021:
                    spec = "pytest>=5,<7"
                else:
                    spec = "pytest>=7,<8"

            filtered: list[str] = []
            for item in pip_list:
                if not isinstance(item, str):
                    continue
                s = item.strip()
                if not s or s.lower().startswith("pytest"):
                    continue
                filtered.append(s)
            filtered.insert(0, spec)
            cfg["pip_installs"] = filtered

        env_profiles[profile] = {
            "pip_installs": cfg.get("pip_installs") or [],
            "extra_pip_installs": cfg.get("extra_pip_installs") or [],
        }
        if isinstance(cfg.get("python_base_image"), str) and cfg.get("python_base_image"):
            env_profiles[profile]["python_base_image"] = cfg["python_base_image"]
        print(
            f"[generate_env_profiles] Profile {profile}: pip_installs={len(env_profiles[profile]['pip_installs'])} extra_pip_installs={len(env_profiles[profile]['extra_pip_installs'])}"
        )

    if not env_profiles:
        # Even when no quarter needs custom packages, write a minimal
        # default profile so that downstream tooling can rely on the
        # presence of an env_profiles JSON file for every repo.
        default_profile = f"{repo_name.value}_default"
        safe_tokens = [t for t in tokens if isinstance(t, str) and t.strip() and not t.strip().startswith(".")]
        env_profiles[default_profile] = {"pip_installs": safe_tokens, "extra_pip_installs": []}
        wrote_custom = False
    else:
        wrote_custom = True

    out_path.write_text(json.dumps(env_profiles, indent=2), encoding="utf-8")

    if wrote_custom:
        print(
            f"[generate_env_profiles] Wrote environment profiles for {repo_name.value} to {out_path}"
        )
    else:
        print(
            f"[generate_env_profiles] No quarter-specific custom env needed for {repo_name.value}; "
            f"wrote minimal default profile to {out_path}"
        )
    return wrote_custom


def refine_env_profile_for_build_failure(
    repo_name_str: str,
    profile: str,
    commit: ParsedCommit,
    build_log: str,
) -> bool:
    """
    Best-effort refinement of an existing env profile when the shared
    per-quarter Docker image fails to build.

    We recompute the repository requirements, feed them together with
    the Docker build error log to the same LLM helper, and, if it
    returns a non-empty extra_pip_installs list, update
    outputs/env_profiles/{repo}_env_profiles.json in-place.
    """
    try:
        repo_name = RepoName(repo_name_str)
    except Exception:
        return False

    out_dir = Path("outputs/env_profiles")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{repo_name.value}_env_profiles.json"

    # Load any existing profile configuration so that the LLM can see
    # what was tried previously for this quarter.
    try:
        current = json.loads(out_path.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            current = {}
    except Exception:
        current = {}

    prev_cfg = current.get(profile) or {}
    prev_extras = prev_cfg.get("extra_pip_installs") or []

    combined_log = ""
    if prev_extras:
        combined_log += (
            "Previous extra_pip_installs for this profile:\n"
            + "\n".join(str(e) for e in prev_extras)
            + "\n\n"
        )
    combined_log += build_log or ""

    args = PRRepoAnalysisTestExtractArgs(repo_name=repo_name)
    repo_dir = args.repo_dir
    try:
        tokens = detect_repo_dependencies(repo_dir)
    except Exception:
        tokens = []
    requirements_blob = "\n".join(tokens)

    cfg = _call_env_llm(
        repo_name,
        profile,
        commit,
        _trim(requirements_blob, 4000),
        build_log=combined_log,
    )
    pip_installs = cfg.get("pip_installs") or []
    extra = cfg.get("extra_pip_installs") or []
    base_image_default = os.environ.get("R2EGYM_DOCKER_BASE_IMAGE", "python:3.11-slim")
    raw_python = None
    if isinstance(cfg.get("python_base_image"), str):
        raw_python = cfg.get("python_base_image")
    elif isinstance(cfg.get("python_version"), str):
        raw_python = cfg.get("python_version")
    min_python = (os.environ.get("R2EGYM_MIN_PYTHON_VERSION") or "3.10").strip() or "3.10"
    normalized_python = _normalize_python_base_image(raw_python, min_version=min_python)
    if not normalized_python:
        normalized_python = _normalize_python_base_image(base_image_default, min_version=min_python)
    if not pip_installs and not extra:
        if not normalized_python:
            return False

    cleaned_pip: list[str] = []
    if isinstance(pip_installs, list):
        for item in pip_installs:
            if isinstance(item, str):
                s = item.strip()
                if s and not s.startswith("."):
                    cleaned_pip.append(s)

    cleaned_extra: list[str] = []
    if isinstance(extra, list):
        for item in extra:
            if isinstance(item, str):
                s = item.strip()
                if s:
                    cleaned_extra.append(s)

    current[profile] = {"pip_installs": cleaned_pip, "extra_pip_installs": cleaned_extra}
    if normalized_python:
        current[profile]["python_base_image"] = normalized_python
    out_path.write_text(json.dumps(current, indent=2), encoding="utf-8")

    print(
        f"[generate_env_profiles] Refined env profile {profile} for {repo_name.value} "
        f"based on Docker build failure; pip_installs={len(cleaned_pip)} extra_pip_installs={len(cleaned_extra)}"
    )
    return True


def main(repo: str = "black") -> None:
    try:
        repo_name = RepoName(repo)
    except Exception:
        print(f"[generate_env_profiles] Unknown repo {repo!r}")
        return
    generate_env_profiles_for_repo(repo_name)


if __name__ == "__main__":
    main()
