import json
import os
import re
import configparser
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Iterable


def _strip_inline_comment(line: str) -> str:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    in_quote = False
    quote_char = ""
    result: list[str] = []
    for char in stripped:
        if char in {"'", '"'}:
            if in_quote and char == quote_char:
                in_quote = False
                quote_char = ""
            elif not in_quote:
                in_quote = True
                quote_char = char
        if char == "#" and not in_quote:
            break
        result.append(char)
    cleaned = "".join(result).strip()
    if cleaned.endswith("\\"):
        cleaned = cleaned[:-1].strip()
    return cleaned


def _dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        key = item.strip()
        if not key or key in seen:
            continue
        seen[key] = None
    return list(seen.keys())


REQUIREMENT_FILENAMES = [
    "requirements.txt",
    "requirements-dev.txt",
    "requirements_dev.txt",
    "requirements-test.txt",
    "requirements_test.txt",
    "dev-requirements.txt",
    "test-requirements.txt",
    "requirements/local.txt",
    "requirements/dev.txt",
    "requirements/test.txt",
]


def _collect_requirement_files(repo_dir: Path) -> list[Path]:
    results: list[Path] = []
    for name in REQUIREMENT_FILENAMES:
        path = repo_dir / name
        if path.exists():
            results.append(path)
    requirements_dir = repo_dir / "requirements"
    if requirements_dir.exists():
        for path in sorted(requirements_dir.rglob("*.txt")):
            if path.is_dir():
                continue
            results.append(path)

    # Deduplicate requirement file paths while preserving order.
    seen: dict[str, None] = {}
    deduped: list[Path] = []
    for p in results:
        key = str(p.resolve())
        if key in seen:
            continue
        seen[key] = None
        deduped.append(p)
    return deduped


def _read_requirement_file(req_path: Path, visited: set[Path]) -> list[str]:
    packages: list[str] = []
    resolved = req_path.resolve()
    if resolved in visited:
        return packages
    visited.add(resolved)
    try:
        lines = req_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return packages
    for line in lines:
        cleaned = _strip_inline_comment(line)
        if not cleaned:
            continue
        if cleaned.startswith(("-r ", "--requirement ")):
            parts = cleaned.split(maxsplit=1)
            if len(parts) == 2:
                nested = (req_path.parent / parts[1]).resolve()
                if nested.exists():
                    packages.extend(_read_requirement_file(nested, visited))
            continue
        if cleaned.startswith(("-e", "--editable")):
            packages.append(".")
            continue
        packages.append(cleaned)
    return packages


def _pep508_name(dep: str) -> str:
    """
    Best-effort extraction of the distribution name from a PEP 508-ish specifier.
    """
    s = (dep or "").strip()
    if not s:
        return ""
    s = s.split(";", 1)[0].strip()
    m = re.match(r"^[A-Za-z0-9_.-]+", s)
    return (m.group(0) if m else "").strip()


def _normalize_dist_name(name: str) -> str:
    return (name or "").strip().lower().replace("_", "-")


def _collect_pyproject_dependencies(repo_dir: Path) -> list[str]:
    pyproject = repo_dir / "pyproject.toml"
    if not pyproject.exists():
        return []

    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []

    if not isinstance(data, dict):
        return []

    project = data.get("project")
    if not isinstance(project, dict):
        return []

    project_name = _normalize_dist_name(str(project.get("name") or ""))

    deps: list[str] = []
    base_deps = project.get("dependencies", [])
    if isinstance(base_deps, list):
        for item in base_deps:
            if isinstance(item, str) and item.strip():
                deps.append(item.strip())

    opt = project.get("optional-dependencies", {})
    if isinstance(opt, dict):
        preferred_keys = {"default", "test", "tests", "testing", "ci"}
        # Prefer commonly-used extras that are needed for basic runtime + tests.
        for key in preferred_keys:
            items = opt.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        deps.append(item.strip())

    # Filter out self-referential requirements like "pkg[test]" that would
    # attempt to install the project from PyPI rather than from the repo checkout.
    filtered: list[str] = []
    for dep in deps:
        name = _normalize_dist_name(_pep508_name(dep))
        if project_name and name == project_name:
            continue
        filtered.append(dep)
    return filtered


def _collect_setup_cfg_dependencies(repo_dir: Path) -> list[str]:
    setup_cfg = repo_dir / "setup.cfg"
    if not setup_cfg.exists():
        return []

    cfg = configparser.ConfigParser()
    try:
        cfg.read(setup_cfg, encoding="utf-8")
    except Exception:
        return []

    deps: list[str] = []
    try:
        raw = cfg.get("options", "install_requires", fallback="")
        for line in (raw or "").splitlines():
            cleaned = _strip_inline_comment(line)
            if cleaned:
                deps.append(cleaned)
    except Exception:
        pass

    # Common extras that approximate runtime+tests needs.
    preferred_extras = {"default", "test", "tests", "testing", "ci"}
    if cfg.has_section("options.extras_require"):
        for extra_name in preferred_extras:
            try:
                raw = cfg.get("options.extras_require", extra_name, fallback="")
            except Exception:
                raw = ""
            for line in (raw or "").splitlines():
                cleaned = _strip_inline_comment(line)
                if cleaned:
                    deps.append(cleaned)

    return deps


def detect_repo_dependencies(repo_dir: Path) -> list[str]:
    """
    Heuristically detect pip dependencies for a repository by scanning
    requirements files and common project metadata.

    This is a lightweight, in-repo adaptation of the logic used in our
    Docker-based environment experiments, but runs entirely locally.
    """
    requirement_files = _collect_requirement_files(repo_dir)
    requirement_tokens: list[str] = []
    visited: set[Path] = set()
    for path in requirement_files:
        requirement_tokens.extend(_read_requirement_file(path, visited))

    candidates: list[str] = []
    candidates.extend(requirement_tokens)

    candidates.extend(_collect_pyproject_dependencies(repo_dir))
    candidates.extend(_collect_setup_cfg_dependencies(repo_dir))

    # Filter out obviously invalid tokens while preserving order.
    normalized: list[str] = []
    for token in _dedupe_preserve_order(candidates):
        cleaned = token.strip()
        if not cleaned:
            continue
        # Skip flags and file references; these should be handled via
        # the original requirements files.
        if cleaned.startswith(("--", "-r", "file:")):
            continue
        # Repo-local specifiers are not meaningful for our quarter-env images.
        if cleaned.startswith(".") or cleaned.startswith(("-e ", "--editable ")):
            continue
        # Very rough sanity check: package names are usually simple.
        if cleaned.startswith("#"):
            continue
        normalized.append(cleaned)

    # Heuristic: some repositories rely on heavy optional test dependencies
    # that are not always captured cleanly via requirements files or extras.
    # For localstack, we see many failures due to missing core libraries
    # used by its pytest plugins and HTTP helpers; include them explicitly.
    if (repo_dir / "localstack").exists():
        extra_pkgs = [
            "boto3",
            "botocore",
            "flask",
            "jinja2",
            "moto",
            "openapi_spec_validator",
        ]
        existing_basenames = {
            t.split("==")[0].split("[")[0] for t in normalized
        }
        for pkg in extra_pkgs:
            if pkg not in existing_basenames:
                normalized.append(pkg)

    return normalized


def load_env_profile_extra_pip_installs(repo_name: str) -> list[str]:
    """
    Load any extra pip packages configured for the current environment
    profile of a repository.

    Profiles are looked up by name, e.g. ``black_2021Q4``, using the
    R2EGYM_ENV_PROFILE environment variable when set, or falling back
    to ``\"{repo_name}_default\"``. Configuration is expected under:

        outputs/env_profiles/{repo_name}_env_profiles.json

    in the same shape as black_env_profiles.json, with a top-level
    mapping from profile name to an object containing an
    ``extra_pip_installs`` list of pip specifiers.
    """
    profile = os.environ.get("R2EGYM_ENV_PROFILE", f"{repo_name}_default")
    cfg_path = Path("outputs/env_profiles") / f"{repo_name}_env_profiles.json"
    if not cfg_path.exists():
        return []

    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    env_cfg = data.get(profile) or {}
    extra = env_cfg.get("extra_pip_installs", [])
    if not isinstance(extra, list):
        return []

    cleaned: list[str] = []
    for item in extra:
        if isinstance(item, str):
            s = item.strip()
            if s:
                cleaned.append(s)
    return cleaned


def load_env_profile_pip_installs(
    repo_name: str,
    *,
    profile: str | None = None,
    include_extra: bool = True,
) -> list[str]:
    """
    Load the full pip install list for an env profile, with optional fallback.

    This supports a newer env_profiles schema that stores a complete list under
    ``pip_installs`` (as opposed to only ``extra_pip_installs``). If the
    requested profile is missing, we fall back to ``{repo_name}_default``.

    When include_extra=True, ``extra_pip_installs`` is appended after
    ``pip_installs`` (deduped, order-preserving).
    """
    resolved_profile = profile or os.environ.get("R2EGYM_ENV_PROFILE", f"{repo_name}_default")
    default_profile = f"{repo_name}_default"

    cfg_path = Path("outputs/env_profiles") / f"{repo_name}_env_profiles.json"
    if not cfg_path.exists():
        return []

    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    if not isinstance(data, dict):
        return []

    env_cfg = data.get(resolved_profile)
    if not isinstance(env_cfg, dict):
        env_cfg = data.get(default_profile)
    if not isinstance(env_cfg, dict):
        env_cfg = {}

    pip_installs = env_cfg.get("pip_installs", [])
    if not isinstance(pip_installs, list):
        pip_installs = []

    extra = env_cfg.get("extra_pip_installs", [])
    if not isinstance(extra, list):
        extra = []

    combined: list[str] = []
    for item in pip_installs:
        if isinstance(item, str):
            s = item.strip()
            if s and not s.startswith("."):
                combined.append(s)
    if include_extra:
        for item in extra:
            if isinstance(item, str):
                s = item.strip()
                if s and not s.startswith("."):
                    combined.append(s)

    return _dedupe_preserve_order(combined)


def get_quarter_env_profile(repo_name: str, commit_date: datetime) -> str:
    """
    Derive a simple per-quarter environment profile name for a repo.

    Example: repo_name='black', commit_date=2022-05-01 -> 'black_2022Q2'.
    """
    try:
        year = commit_date.year
        quarter = (commit_date.month - 1) // 3 + 1
    except Exception:
        return f"{repo_name}_default"
    return f"{repo_name}_{year}Q{quarter}"
