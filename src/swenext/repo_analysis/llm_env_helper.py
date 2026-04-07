import os
from datetime import datetime
from pathlib import Path
from typing import Iterable

from swenext.repo_analysis.env_profile import detect_repo_dependencies


def _read_file_snippet(path: Path, max_chars: int = 4000) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    if len(text) > max_chars:
        return text[: max_chars // 2] + "\n\n...TRUNCATED...\n\n" + text[-max_chars // 2 :]
    return text


def _gather_project_context(repo_dir: Path) -> str:
    parts: list[str] = []
    for name in ["pyproject.toml", "setup.cfg", "setup.py"]:
        p = repo_dir / name
        if p.exists():
            parts.append(f"===== {name} =====\n{_read_file_snippet(p)}\n")
    # Best-effort: include top-level requirements file content if present.
    for name in [
        "requirements.txt",
        "requirements-dev.txt",
        "requirements_test.txt",
        "requirements-test.txt",
    ]:
        p = repo_dir / name
        if p.exists():
            parts.append(f"===== {name} =====\n{_read_file_snippet(p)}\n")
    return "\n".join(parts).strip()


def _openai_client():
    """
    Lazily construct an OpenAI client if the SDK and API key are available.

    Returns None if either the package or OPENAI_API_KEY are missing.
    """
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    try:
        from openai import OpenAI  # type: ignore
    except Exception:
        return None
    return OpenAI()


def suggest_additional_dependencies(
    repo_dir: Path,
    install_log: str,
    base_candidates: Iterable[str] | None = None,
    max_suggestions: int = 8,
) -> list[str]:
    """
    Use an LLM (if configured) to propose additional pip packages to install,
    based on project metadata and the install error log.

    If no LLM credentials are configured, or if the request fails, returns [].
    """
    client = _openai_client()
    if client is None:
        return []

    # Gather project context and static dependency candidates.
    context = _gather_project_context(repo_dir)
    static_tokens = list(base_candidates or detect_repo_dependencies(repo_dir))
    static_summary = ", ".join(static_tokens[:40])

    # Truncate install log to keep prompt size manageable.
    log = install_log or ""
    if len(log) > 6000:
        log = log[:3000] + "\n\n...TRUNCATED...\n\n" + log[-3000:]

    system_prompt = (
        "You are an expert Python environment engineer. "
        "Given a repository's metadata and a failing installation log, "
        "you must suggest a minimal set of additional pip packages that "
        "should be installed into the project's virtualenv to fix missing "
        "dependencies. Avoid reinstalling common tools (pip, setuptools, "
        "wheel) and avoid changing Python itself."
    )

    user_prompt = f"""
Repository metadata (pyproject / setup / requirements snippets):
{context or '(no metadata snippets available)'}

Static dependency tokens detected from requirements/setup:
{static_summary or '(none detected)'}

Install / setup log (from `bash install.sh`):
{log}

Based on the above, decide which extra pip packages (if any) should be installed
into the venv using `python -m pip install --ignore-installed ...`.

Respond strictly as a JSON object with the following shape:

{{
  "pip_packages": ["package-or-specifier", "..."]
}}

Guidelines:
- Only include package names or specifiers that should be passed directly to pip.
- Do not include commands, flags, or shell snippets.
- Prefer the smallest set of packages that plausibly fix the missing dependencies.
- If no additional packages are needed, return an empty list.
"""
    try:
        response = client.chat.completions.create(
            model=os.environ.get("LLM_ENV_MODEL", "gpt-4.1-mini"),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
        )
    except Exception:
        return []

    try:
        content = (response.choices[0].message.content or "").strip()
    except Exception:
        return []

    import json

    try:
        payload = json.loads(content)
    except Exception:
        # As a fallback, try to extract a JSON object from the text.
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1 and start < end:
            try:
                payload = json.loads(content[start : end + 1])
            except Exception:
                return []
        else:
            return []

    raw_list = payload.get("pip_packages") or []
    if not isinstance(raw_list, list):
        return []

    suggestions: list[str] = []
    for item in raw_list:
        if not isinstance(item, str):
            continue
        token = item.strip()
        if not token:
            continue
        suggestions.append(token)

    # Deduplicate and cap the number of suggestions.
    seen: set[str] = set()
    final: list[str] = []
    for token in suggestions:
        if token in seen:
            continue
        seen.add(token)
        final.append(token)
        if len(final) >= max_suggestions:
            break

    return final


def infer_python_version_for_repo(
    repo_dir: Path,
    commit_date: datetime,
    candidates: Iterable[str],
) -> str | None:
    """
    Use an LLM (if configured) to choose a Python version from a small set
    of candidate versions for a given repository/commit date.

    Returns the chosen version string (e.g., \"3.10\") or None on failure.
    """
    client = _openai_client()
    if client is None:
        return None

    context = _gather_project_context(repo_dir)
    static_tokens = list(detect_repo_dependencies(repo_dir))
    static_summary = ", ".join(static_tokens[:40])
    candidate_list = [str(c).strip() for c in candidates if str(c).strip()]
    if not candidate_list:
        return None
    candidates_str = ", ".join(candidate_list)

    system_prompt = (
        "You are an expert Python packaging and test-environment engineer. "
        "Given a repository's metadata and a commit date, you must choose the "
        "most appropriate Python version (from a small candidate set) to run "
        "pytest-based tests for that commit. Prefer the newest candidate that "
        "is likely compatible with the codebase at that time, but avoid versions "
        "that are clearly too new for the metadata or syntax."
    )

    user_prompt = f"""
Commit date: {commit_date.isoformat()}

Candidate Python versions (pick exactly one of these):
{candidates_str}

Repository metadata (pyproject / setup / requirements snippets):
{context or '(no metadata snippets available)'}

Static dependency tokens detected from requirements/setup:
{static_summary or '(none detected)'}

Respond strictly as a JSON object with the following shape:

{{
  "python_version": "3.x"
}}

Guidelines:
- The value must be a string equal to one of the candidate versions.
- Prefer the highest candidate that is consistent with the metadata.
- If metadata is ambiguous, choose a conservative but reasonably recent candidate.
"""
    try:
        response = client.chat.completions.create(
            model=os.environ.get("LLM_ENV_MODEL", "gpt-4.1-mini"),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
        )
    except Exception:
        return None

    try:
        content = (response.choices[0].message.content or "").strip()
    except Exception:
        return None

    import json

    try:
        payload = json.loads(content)
    except Exception:
        start = content.find("{")
        end = content.rfind("}")
        if start == -1 or end == -1 or start >= end:
            return None
        try:
            payload = json.loads(content[start : end + 1])
        except Exception:
            return None

    version = payload.get("python_version")
    if not isinstance(version, str):
        return None
    version = version.strip()
    if version not in candidate_list:
        return None
    return version


def infer_pytest_spec_for_repo(
    repo_dir: Path,
    commit_date: datetime,
    candidates: Iterable[str],
) -> str | None:
    """
    Use an LLM (if configured) to choose a pytest version specifier from a
    small candidate set for a given repository/commit date.

    Returns the chosen specifier string (e.g., \"pytest<4\") or None on failure.
    """
    client = _openai_client()
    if client is None:
        return None

    context = _gather_project_context(repo_dir)
    static_tokens = list(detect_repo_dependencies(repo_dir))
    static_summary = ", ".join(static_tokens[:40])
    candidate_list = [str(c).strip() for c in candidates if str(c).strip()]
    if not candidate_list:
        return None
    candidates_str = ", ".join(candidate_list)

    system_prompt = (
        "You are an expert in pytest and its historical version compatibility. "
        "Given a repository's metadata and a commit date, you must choose the "
        "most appropriate pytest version constraint (from a small candidate set) "
        "to run tests for that time period. Prefer the newest compatible range "
        "that is unlikely to break older warning filters or internal APIs."
    )

    user_prompt = f"""
Commit date: {commit_date.isoformat()}

Candidate pytest version specifiers (pick exactly one of these):
{candidates_str}

Repository metadata (pyproject / setup / requirements snippets):
{context or '(no metadata snippets available)'}

Static dependency tokens detected from requirements/setup:
{static_summary or '(none detected)'}

Respond strictly as a JSON object with the following shape:

{{
  "pytest_spec": "pytest<4"
}}

Guidelines:
- The value must be a string equal to one of the candidate specifiers.
- For very old commits (around 2015-2017), prefer pre-4.0 pytest to keep legacy "
  "warnings and internals (e.g. RemovedInPytest4Warning) available.
- For moderately old commits, move to newer ranges but avoid pytest 8+ unless the "
  "metadata clearly indicates support.
"""
    try:
        response = client.chat.completions.create(
            model=os.environ.get("LLM_ENV_MODEL", "gpt-4.1-mini"),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
        )
    except Exception:
        return None

    try:
        content = (response.choices[0].message.content or "").strip()
    except Exception:
        return None

    import json

    try:
        payload = json.loads(content)
    except Exception:
        start = content.find("{")
        end = content.rfind("}")
        if start == -1 or end == -1 or start >= end:
            return None
        try:
            payload = json.loads(content[start : end + 1])
        except Exception:
            return None

    spec = payload.get("pytest_spec")
    if not isinstance(spec, str):
        return None
    spec = spec.strip()
    if spec not in candidate_list:
        return None
    return spec

