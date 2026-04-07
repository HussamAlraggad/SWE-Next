import os
import json
import math
import re
import shlex
import shutil
import traceback
import subprocess
import warnings
import base64
from datetime import datetime
from pathlib import Path
from pathlib import PurePosixPath
from collections import Counter
from multiprocessing import Pool

import tqdm
import fire

from r2e.paths import REPOS_DIR
from swenext.bash_utils import run_subprocess_shell
from swenext.commit_models.diff_classes import ParsedCommit
from swenext.repo_analysis.load_repo_commits import load_commits
from swenext.repo_analysis.build_syn_issue import build_syn_issue
from swenext.repo_analysis.repo_testheuristics import repo_heuristics
from swenext.repo_analysis.repo_analysis_args import RepoAnalysisTestExtractArgs
from swenext.repo_analysis.execution_result_analysis import (
    ExecutionResult,
    CommitExecutionType,
)
from swenext.repo_analysis.env_profile import (
    detect_repo_dependencies,
    get_quarter_env_profile,
    load_env_profile_extra_pip_installs,
    load_env_profile_pip_installs,
)
from swenext.repo_analysis.llm_env_helper import (
    suggest_additional_dependencies,
    infer_python_version_for_repo,
)
from swenext.docker_ref_utils import repo_component_for_repo_key


# Silence noisy SyntaxWarning spam (e.g., "invalid escape sequence")
# emitted while parsing upstream source snippets during analysis. These
# warnings are not actionable in this pipeline and otherwise interleave
# with tqdm progress bars.
warnings.filterwarnings(
    "ignore",
    message="invalid escape sequence",
    category=SyntaxWarning,
)


def create_tests(
    temp_repo_dir: Path, test_codes: list[str], test_code_files: list[str]
):
    Path(temp_repo_dir / "r2e_tests").mkdir(exist_ok=True)

    with open(temp_repo_dir / "r2e_tests" / "__init__.py", "w") as fp:
        fp.write("")

    for test_code, test_file_name in zip(test_codes, test_code_files):
        test_file_path = temp_repo_dir / "r2e_tests" / test_file_name
        with open(test_file_path, "w") as f:
            f.write(test_code)

    ## HEURISTIC: Pillow has a helper module which is not copied so manaully copying it
    # IDEALLY (TODO:): do dependency or import level slicing but that would be slower (and annoying)

    helper_path = temp_repo_dir / "Tests" / "helper.py"

    misc_files: list[Path] = [helper_path]
    for misc_file in misc_files:
        if misc_file.exists():
            new_file = temp_repo_dir / "r2e_tests" / os.path.basename(misc_file)
            with open(misc_file) as rfp, open(new_file, "w") as wfp:
                wfp.write(rfp.read())


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    raw = str(raw).strip().lower()
    return raw in ("1", "true", "yes", "y", "on")


def _sanitize_repo_rel_path(path: str) -> str | None:
    """
    Return a safe repo-relative POSIX path, or None if unsafe.

    We reject absolute paths and any path that traverses out of the repo.
    """
    if not isinstance(path, str):
        return None
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p:
        return None
    try:
        pp = PurePosixPath(p)
    except Exception:
        return None
    if pp.is_absolute():
        return None
    if any(part in ("..", "") for part in pp.parts):
        return None
    return pp.as_posix()


def _build_run_tests_sh_preserve_paths(
    *,
    test_cmd: str,
    test_file_names: list[str],
    test_file_paths: list[str],
) -> str | None:
    """
    Build a run_tests.sh that:
    - copies synthetic r2e_tests/<name> into original repo-relative <path>,
    - runs pytest on the original paths (excluding conftest.py),
    - then restores the repo to a clean git state.

    Returns None when we cannot safely rewrite the command.
    """
    try:
        parts = shlex.split(test_cmd)
    except Exception:
        return None

    if not parts or parts[-1] not in ("r2e_tests", "./r2e_tests"):
        return None
    if not (
        isinstance(test_file_names, list)
        and isinstance(test_file_paths, list)
        and len(test_file_names) == len(test_file_paths)
    ):
        return None

    mapping: list[tuple[str, str]] = []
    run_paths: list[str] = []
    for name, path in zip(test_file_names, test_file_paths):
        if not isinstance(name, str) or not name.strip():
            continue
        safe_path = _sanitize_repo_rel_path(path) if isinstance(path, str) else None
        if not safe_path:
            continue
        mapping.append((name.strip(), safe_path))
        base = safe_path.rsplit("/", 1)[-1].lower()
        if base == "conftest.py" or base == "__init__.py":
            continue
        # Only run files that look like pytest test modules; this avoids
        # accidentally collecting helper modules under tests/ (e.g. mocks.py)
        # which can change import semantics when executed as a test module.
        if base.startswith("test_") or base.endswith("_test.py"):
            run_paths.append(safe_path)

    if not run_paths:
        return None

    # Rewrite "... pytest ... r2e_tests" -> "... pytest ... <run_paths...>"
    rewritten = shlex.join(parts[:-1] + run_paths)

    map_payload = {"names": [n for (n, _) in mapping], "paths": [p for (_, p) in mapping]}
    map_b64 = base64.b64encode(json.dumps(map_payload).encode("utf-8")).decode("ascii")

    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "\n"
        "# Run from the repo root.\n"
        "cd \"$(dirname \"$0\")\"\n"
        "export REPO_ROOT=\"$PWD\"\n"
        "\n"
        "PY=\".venv/bin/python\"\n"
        "if [ ! -x \"$PY\" ] && command -v python >/dev/null 2>&1; then PY=\"python\"; fi\n"
        "if [ ! -x \"$PY\" ]; then\n"
        "  echo \"No python interpreter found\" >&2\n"
        "  exit 127\n"
        "fi\n"
        "\n"
        f"export MAP_B64='{map_b64}'\n"
        "\n"
        "# Copy synthetic tests into their original repo-relative paths.\n"
        "\"$PY\" - <<'PY'\n"
        "import base64, json, os, shutil\n"
        "from pathlib import Path\n"
        "\n"
        "repo = Path(os.environ.get('REPO_ROOT', '.')).resolve()\n"
        "mp = json.loads(base64.b64decode(os.environ['MAP_B64']).decode('utf-8'))\n"
        "names = mp.get('names') or []\n"
        "paths = mp.get('paths') or []\n"
        "for name, rel in zip(names, paths):\n"
        "    if not isinstance(name, str) or not isinstance(rel, str):\n"
        "        continue\n"
        "    src = repo / 'r2e_tests' / name\n"
        "    dst = repo / rel\n"
        "    if not src.is_file():\n"
        "        continue\n"
        "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
        "    shutil.copyfile(src, dst)\n"
        "PY\n"
        "\n"
        "set +e\n"
        f"{rewritten}\n"
        "RC=$?\n"
        "set -e\n"
        "\n"
        "# Restore the working tree to the checked-out commit.\n"
        "if git -C \"$REPO_ROOT\" rev-parse --is-inside-work-tree >/dev/null 2>&1; then\n"
        "  \"$PY\" - <<'PY'\n"
        "import base64, json, os, subprocess\n"
        "from pathlib import Path\n"
        "\n"
        "repo = Path(os.environ.get('REPO_ROOT', '.')).resolve()\n"
        "mp = json.loads(base64.b64decode(os.environ['MAP_B64']).decode('utf-8'))\n"
        "paths = mp.get('paths') or []\n"
        "\n"
        "def is_tracked(p: str) -> bool:\n"
        "    try:\n"
        "        subprocess.run(['git','-C',repo.as_posix(),'ls-files','--error-unmatch',p],\n"
        "                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)\n"
        "        return True\n"
        "    except Exception:\n"
        "        return False\n"
        "\n"
        "for rel in paths:\n"
        "    if not isinstance(rel, str) or not rel:\n"
        "        continue\n"
        "    if is_tracked(rel):\n"
        "        subprocess.run(['git','-C',repo.as_posix(),'checkout','--',rel],\n"
        "                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    else:\n"
        "        try:\n"
        "            (repo / rel).unlink(missing_ok=True)\n"
        "        except Exception:\n"
        "            pass\n"
        "PY\n"
        "fi\n"
        "\n"
        "exit \"$RC\"\n"
    )


def _allowed_python_versions_for_commit(commit_date: datetime) -> list[str]:
    """
    Derive a small set of candidate Python versions for a commit date.

    Older commits lean towards older but still supported 3.x versions,
    while newer commits can consider more recent interpreters. We keep
    the set small so that LLM-based selection stays well constrained.
    """
    try:
        year = commit_date.year
    except Exception:
        return ["3.10"]

    if year <= 2017:
        return ["3.7", "3.8"]
    if year <= 2019:
        return ["3.7", "3.8", "3.9"]
    if year <= 2021:
        return ["3.8", "3.9"]
    if year <= 2022:
        return ["3.8", "3.9", "3.10"]
    return ["3.9", "3.10", "3.11"]


def _version_tuple(v: str) -> tuple[int, int]:
    parts = v.split(".")
    if len(parts) < 2:
        return 0, 0
    try:
        return int(parts[0]), int(parts[1])
    except Exception:
        return 0, 0


def _satisfies_constraint(version: str, op: str, bound: str) -> bool:
    v = _version_tuple(version)
    b = _version_tuple(bound)
    if op == ">=":
        return v >= b
    if op == "<=":
        return v <= b
    if op == ">":
        return v > b
    if op == "<":
        return v < b
    if op in ("==", "==="):
        return v == b
    if op == "~=":
        # Roughly: compatible release, treat as >= bound.
        return v >= b
    return True


def _parse_python_image_version(image: str) -> tuple[int, int, str] | None:
    """
    Parse docker base images like:
      - python:3.11-slim
      - python:3.10
      - python:3.9-slim-bookworm

    Returns (major, minor, suffix) where suffix includes the leading "-" (or "").
    """
    img = (image or "").strip()
    m = re.match(r"^python:(\\d+)\\.(\\d+)([^\\s]*)$", img)
    if not m:
        return None
    try:
        major = int(m.group(1))
        minor = int(m.group(2))
    except Exception:
        return None
    return major, minor, m.group(3) or ""


def _enforce_min_python_base_image(base_image: str, *, min_version: str) -> str:
    """
    Keep the pipeline on a supported Python where possible.

    Practical guardrail: env_profiles may cache an older base image
    (e.g., python:3.9-slim), but pinned dependencies can require >=3.10
    and make the quarter env image unbuildable.
    """
    parsed = _parse_python_image_version(base_image)
    if not parsed:
        return base_image
    major, minor, suffix = parsed
    if major != 3:
        return base_image

    min_parsed = _parse_python_image_version(f"python:{min_version}-slim")
    if not min_parsed:
        return base_image
    _min_major, min_minor, _ = min_parsed
    if minor >= min_minor:
        return base_image

    suffix_no_digest = suffix.split("@", 1)[0]
    return f"python:{min_version}{suffix_no_digest}"


def _infer_python_version_from_metadata(
    repo_dir: Path,
    commit_date: datetime,
    candidates: list[str],
) -> str | None:
    """
    Best-effort static inference of a suitable Python version using
    python_requires / requires-python metadata from pyproject/setup.

    Returns a version string from candidates or None if inconclusive.
    """
    spec: str | None = None

    pyproject = repo_dir / "pyproject.toml"
    if pyproject.exists():
        try:
            text = pyproject.read_text(encoding="utf-8")
        except OSError:
            text = ""
        m = re.search(r"requires-python\s*=\s*[\"']([^\"']+)[\"']", text)
        if m:
            spec = m.group(1).strip()

    if spec is None:
        setup_cfg = repo_dir / "setup.cfg"
        if setup_cfg.exists():
            try:
                text = setup_cfg.read_text(encoding="utf-8")
            except OSError:
                text = ""
            m = re.search(r"python_requires\s*=\s*([^\n]+)", text)
            if m:
                spec = m.group(1).strip()

    if spec is None:
        setup_py = repo_dir / "setup.py"
        if setup_py.exists():
            try:
                text = setup_py.read_text(encoding="utf-8")
            except OSError:
                text = ""
            m = re.search(r"python_requires\s*=\s*[\"']([^\"']+)[\"']", text)
            if m:
                spec = m.group(1).strip()

    if not spec:
        return None

    tokens = [t.strip() for t in spec.split(",") if t.strip()]
    constraints: list[tuple[str, str]] = []
    for tok in tokens:
        m = re.match(r"(<=|>=|==|~=|>|<)\s*([0-9]+\.[0-9]+)", tok)
        if not m:
            continue
        op, bound = m.group(1), m.group(2)
        constraints.append((op, bound))

    if not constraints:
        return None

    valid: list[str] = []
    for v in candidates:
        if all(_satisfies_constraint(v, op, bound) for op, bound in constraints):
            valid.append(v)

    if not valid:
        return None

    return valid[-1]


def _choose_python_base_image(
    repo_name: str,
    profile: str,
    commit: ParsedCommit,
    repo_dir: Path,
) -> str:
    """
    Select a Docker base image for the shared per-quarter test
    environment, using:

      1) Explicit override via R2EGYM_DOCKER_BASE_IMAGE, if set.
      2) Any python_base_image stored in outputs/env_profiles.
      3) Static metadata rules (python_requires / requires-python).
      4) LLM-guided selection from a small candidate set.
      5) Date-based fallback mapping when everything else fails.
    """
    explicit = os.environ.get("R2EGYM_DOCKER_BASE_IMAGE")
    if explicit:
        return explicit

    min_version = (os.environ.get("R2EGYM_MIN_PYTHON_VERSION") or "3.10").strip() or "3.10"

    cfg_path = Path("outputs") / "env_profiles" / f"{repo_name}_env_profiles.json"
    current: dict = {}
    profile_cfg: dict = {}
    if cfg_path.exists():
        try:
            current = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(current, dict):
                current = {}
        except Exception:
            current = {}
        profile_cfg = current.get(profile) or {}
        if isinstance(profile_cfg, dict):
            stored = profile_cfg.get("python_base_image")
            if isinstance(stored, str) and stored.strip():
                chosen = _enforce_min_python_base_image(stored.strip(), min_version=min_version)
                if chosen != stored.strip():
                    try:
                        profile_cfg["python_base_image"] = chosen
                        current[profile] = profile_cfg
                        cfg_path.parent.mkdir(parents=True, exist_ok=True)
                        cfg_path.write_text(json.dumps(current, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                return chosen
        else:
            profile_cfg = {}

    candidates = _allowed_python_versions_for_commit(commit.commit_date)
    version = _infer_python_version_from_metadata(repo_dir, commit.commit_date, candidates)

    if version is None:
        try:
            version = infer_python_version_for_repo(repo_dir, commit.commit_date, candidates)
        except Exception:
            version = None

    if version is None:
        version = candidates[-1] if candidates else "3.10"

    base_image = f"python:{version}-slim"
    base_image = _enforce_min_python_base_image(base_image, min_version=min_version)

    # Persist the choice back to the env_profiles JSON so that
    # subsequent runs for this repo/quarter reuse it without
    # re-invoking the LLM.
    try:
        if not isinstance(current, dict):
            current = {}
        if not isinstance(profile_cfg, dict):
            profile_cfg = {}
        if not profile_cfg.get("python_base_image"):
            profile_cfg["python_base_image"] = base_image
            current[profile] = profile_cfg
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(current, indent=2), encoding="utf-8")
    except Exception:
        # Persisting the hint is best-effort only.
        pass

    return base_image


def _compute_profile_and_extras(repo_name: str, commit: ParsedCommit) -> tuple[str, list[str]]:
    """
    For a given repo/commit, derive the per-quarter environment profile
    name and load any configured extra pip installs from
    outputs/env_profiles/{repo}_env_profiles.json.
    """
    try:
        profile = get_quarter_env_profile(repo_name, commit.commit_date)
    except Exception:
        profile = f"{repo_name}_default"

    prev = os.environ.get("R2EGYM_ENV_PROFILE")
    try:
        os.environ["R2EGYM_ENV_PROFILE"] = profile
        extras = load_env_profile_extra_pip_installs(repo_name)
    finally:
        if prev is None:
            os.environ.pop("R2EGYM_ENV_PROFILE", None)
        else:
            os.environ["R2EGYM_ENV_PROFILE"] = prev
    return profile, extras


def _render_profile_based_dockerfile(
    repo_name: str,
    profile: str,
    extra_deps: list[str],
) -> str:
    """
    Render a generic, profile-aware Dockerfile for a commit when no
    repo-specific base Dockerfile template exists.

    The image:
      - uses a simple Python base image (configurable via
        R2EGYM_DOCKER_BASE_IMAGE)
      - installs git/build-essential
      - copies the prepared per-commit repo dir into /workspace
      - installs uv and runs bash install.sh (repo-specific logic)
      - applies any extra pip specifiers from the per-quarter
        env profile into the .venv, if present.
    """
    base_image = os.environ.get("R2EGYM_DOCKER_BASE_IMAGE", "python:3.11-slim")

    lines: list[str] = [
        f"FROM {base_image}",
        "",
        "ENV DEBIAN_FRONTEND=noninteractive \\",
        "    PYTHONUNBUFFERED=1 \\",
        "    PIP_DISABLE_PIP_VERSION_CHECK=1 \\",
        f"    R2EGYM_ENV_PROFILE={profile}",
        "",
        "RUN apt-get update \\",
        " && apt-get install -y --no-install-recommends git build-essential \\",
        " && rm -rf /var/lib/apt/lists/*",
        "",
        "WORKDIR /workspace",
        "COPY . /workspace",
        "",
        "# Install uv and configure the repo-specific environment via install.sh",
        "RUN python -m pip install --no-cache-dir uv",
        "",
        "RUN bash install.sh || (echo '[profile_docker] install.sh failed during build' && exit 1)",
    ]

    if extra_deps:
        # Apply profile-specific extra pip installs inside the venv if it exists.
        # We quote each specifier so that environment markers like
        # \"tomli>=1.1.0; python_version < '3.11'\" are passed correctly to pip
        # instead of being interpreted by the shell.
        joined = " ".join(shlex.quote(dep) for dep in extra_deps)
        lines.extend(
            [
                "",
                "# Apply per-quarter extra pip installs (if any) into the venv",
                "RUN if [ -d '.venv' ]; then \\",
                f"      .venv/bin/python -m pip install --no-cache-dir --ignore-installed {joined} ; \\",
                "    fi",
            ]
        )

    lines.extend(
        [
            "",
            'CMD ["bash"]',
        ]
    )

    return "\n".join(lines) + "\n"


def _quarter_image_tag(repo_name: str, profile: str) -> str:
    """
    Construct a stable Docker image tag for a shared per-quarter test
    environment for a given repository.
    """
    repo_comp = repo_component_for_repo_key(repo_name)
    profile_comp = repo_component_for_repo_key(profile)
    return f"r2egym-{repo_comp}-{profile_comp}-quarter-env"


def _render_quarter_env_dockerfile(
    repo_name: str,
    profile: str,
    extra_deps: list[str],
    base_image: str | None = None,
) -> str:
    """
    Render a Dockerfile for a shared, per-quarter test environment.

    The image:
      - uses a simple Python base image (configurable via
        R2EGYM_DOCKER_BASE_IMAGE and/or per-quarter profiling)
      - installs git/build-essential
      - creates a global venv at /env/.venv with pytest and any
        profile-specific extra pip dependencies installed
      - leaves /workspace empty; per-commit repos are mounted at
        runtime, and tests run against that code while reusing the
        shared venv via a .venv symlink.
    """
    if base_image is None:
        base_image = os.environ.get("R2EGYM_DOCKER_BASE_IMAGE", "python:3.11-slim")

    lines: list[str] = [
        f"FROM {base_image}",
        "",
        "ENV DEBIAN_FRONTEND=noninteractive \\",
        "    PYTHONUNBUFFERED=1 \\",
        "    PIP_DISABLE_PIP_VERSION_CHECK=1 \\",
        f"    R2EGYM_ENV_PROFILE={profile}",
        "",
        "RUN apt-get update \\",
        " && apt-get install -y --no-install-recommends git build-essential \\",
        " && rm -rf /var/lib/apt/lists/*",
        "",
        "WORKDIR /env",
        "# Create a shared virtualenv for tests",
        "RUN python -m venv /env/.venv \\",
        " && /env/.venv/bin/python -m pip install --upgrade pip",
    ]

    # Prefer letting per-quarter env profiles (extra_deps) decide
    # the exact pytest / pytest-xdist versions. As a safety net for
    # quarters where no pytest spec is present, install a baseline
    # pytest toolchain so that tests can still run.
    has_pytest_spec = False
    for dep in extra_deps or []:
        d = (dep or "").strip().lower()
        if d.startswith("pytest"):
            has_pytest_spec = True
            break

    if not has_pytest_spec:
        lines.append(
            "RUN /env/.venv/bin/python -m pip install --no-cache-dir pytest pytest-xdist"
        )

    if extra_deps:
        # Shared quarter environments are built under /env without the
        # repository source tree present, so any repo-local specifiers
        # such as ".", "-e .", or ".[extra]" are not meaningful here
        # and will cause pip to fail with "Directory '.' is not
        # installable". Filter these out while preserving other
        # package/version pins so that quarter images can still be
        # built and reused across commits.
        safe_deps: list[str] = []
        for dep in extra_deps:
            d = (dep or "").strip()
            if not d:
                continue
            if d.startswith("."):
                continue
            safe_deps.append(d)

        if safe_deps:
            # Quote each extra dependency so that any environment markers
            # (e.g., \"pkg>=1; python_version < '3.11'\") are handled by pip
            # rather than by the shell.
            joined = " ".join(shlex.quote(dep) for dep in safe_deps)
            lines.extend(
                [
                    "",
                    "# Apply per-quarter extra pip installs into the shared venv",
                    "RUN /env/.venv/bin/python -m pip install --no-cache-dir --ignore-installed "
                    + joined,
                ]
            )

    lines.extend(
        [
            "",
            "WORKDIR /workspace",
            'CMD ["bash"]',
        ]
    )

    return "\n".join(lines) + "\n"


def _ensure_quarter_docker_image(
    repo_name: str,
    commit: ParsedCommit,
    repo_dir: Path,
) -> tuple[str | None, str]:
    """
    Ensure that a shared per-quarter Docker image exists for the given
    repo/commit. Returns (image_tag, profile); on failure, (None, profile).
    """
    profile, extras = _compute_profile_and_extras(repo_name, commit)
    pip_installs = load_env_profile_pip_installs(repo_name, profile=profile, include_extra=True)
    deps_for_quarter_env = pip_installs or extras
    image_tag = _quarter_image_tag(repo_name, profile)

    # Fast path: image already exists locally.
    try:
        res = subprocess.run(
            ["docker", "image", "inspect", image_tag],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return image_tag, profile
    except Exception:
        # Fall back to build attempt below.
        pass

    base_image = _choose_python_base_image(repo_name, profile, commit, repo_dir)
    dockerfile_content = _render_quarter_env_dockerfile(
        repo_name,
        profile,
        deps_for_quarter_env,
        base_image=base_image,
    )

    build_dir = Path("outputs") / "env_docker" / repo_name / profile
    build_dir.mkdir(parents=True, exist_ok=True)
    dockerfile_path = build_dir / "Dockerfile"
    dockerfile_path.write_text(dockerfile_content, encoding="utf-8")

    build_proc = subprocess.run(
        ["docker", "build", "-t", image_tag, build_dir.as_posix()],
        capture_output=True,
        text=True,
    )
    if build_proc.returncode != 0:
        msg = (
            f"[quarter_env] Failed to build Docker image {image_tag}: "
            f"{build_proc.stderr}"
        )
        print(msg)

        # Best-effort: refine the env profile for this
        # repo/quarter using the Docker build log so that
        # subsequent runs can benefit from a more robust
        # configuration. We do not retry the build here; the
        # caller will fall back to the per-commit venv-based
        # pipeline for this commit.
        try:
            from swenext.repo_analysis.generate_env_profiles import (
                refine_env_profile_for_build_failure,
            )

            refined = refine_env_profile_for_build_failure(
                repo_name_str=repo_name,
                profile=profile,
                commit=commit,
                build_log=build_proc.stderr or "",
            )
            if refined:
                print(
                    f"[quarter_env] Updated env profile {profile} for {repo_name} "
                    "based on Docker build failure."
                )
        except Exception:
            # Refinement is best-effort and should never break the pipeline.
            pass

        return None, profile

    return image_tag, profile


def try_quarter_docker_env(
    commit: ParsedCommit,
    args: RepoAnalysisTestExtractArgs,
    repo_dir: Path,
    test_file_codes: list[str],
    test_file_names: list[str],
    test_file_paths: list[str],
) -> ExecutionResult | None:
    """
    Run tests for a commit using a shared per-quarter Docker image.

    We mount the per-commit repo under /workspace, symlink the shared
    /env/.venv into .venv so that existing run_tests.sh commands keep
    working, and run tests for the new and old commits inside the same
    container to reuse the environment.
    """
    image_tag, profile = _ensure_quarter_docker_image(
        args.repo_id,
        commit,
        repo_dir,
    )
    if image_tag is None:
        return None

    # Defensive normalization: some parsers yield Path-like objects for file names.
    # The ExecutionResult schema requires list[str] for test_file_paths.
    test_file_paths = [str(p) for p in list(test_file_paths)]

    script = f"""
	set -e
	cd /workspace

git config --global --add safe.directory /workspace || true

if [ ! -d "/env/.venv" ]; then
  echo "[quarter_env] missing /env/.venv in container" >&2
fi

if [ ! -d ".venv" ]; then
  ln -s /env/.venv .venv 2>/dev/null || true
fi

NEW_RC=0
bash -lc "bash run_tests.sh" > /tmp/new_stdout.log 2> /tmp/new_stderr.log || NEW_RC=$?

OLD_RC=0
git checkout {commit.old_commit_hash}
bash -lc "bash run_tests.sh" > /tmp/old_stdout.log 2> /tmp/old_stderr.log || OLD_RC=$?

export NEW_RC OLD_RC

python - << 'EOF'
import json, os

def read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""

payload = {{
    "new_returncode": int(os.environ.get("NEW_RC", "0")),
    "new_stdout": read("/tmp/new_stdout.log"),
    "new_stderr": read("/tmp/new_stderr.log"),
    "old_returncode": int(os.environ.get("OLD_RC", "0")),
    "old_stdout": read("/tmp/old_stdout.log"),
    "old_stderr": read("/tmp/old_stderr.log"),
}}

print(json.dumps(payload))
EOF
"""

    host_repo_dir = repo_dir.resolve()

    cmd = [
        "docker",
        "run",
        "--rm",
        "-e",
        f"R2EGYM_ENV_PROFILE={profile}",
        "-e",
        "HOME=/tmp",
        "-e",
        "XDG_CONFIG_HOME=/tmp",
        "-w",
        "/workspace",
    ]

    # Run the container as the current host user so that any files
    # created under the mounted /workspace directory are owned by the
    # same UID/GID, avoiding permission issues when cleaning up or
    # reusing per-commit repos on the host.
    if hasattr(os, "getuid"):
        cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])

    cmd.extend(
        [
            "-v",
            f"{host_repo_dir.as_posix()}:/workspace",
            image_tag,
            "bash",
            "-lc",
            script,
        ]
    )

    timeout_env = os.environ.get("R2EGYM_DOCKER_TEST_TIMEOUT_SECS")
    try:
        timeout_secs = int(timeout_env) if timeout_env else 600
    except (TypeError, ValueError):
        timeout_secs = 600

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_secs,
        )
    except subprocess.TimeoutExpired:
        msg = (
            f"[quarter_env] Docker test run timed out after {timeout_secs} seconds "
            f"for {args.repo_id} {commit.new_commit_hash}"
        )
        print(msg)
        return ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=list(test_file_codes),
            test_file_names=list(test_file_names),
            test_file_paths=list(test_file_paths),
            setup_res_code=0,
            setup_res_stdout="",
            setup_res_stderr="",
            new_commit_res_code=1,
            new_commit_res_stdout="",
            new_commit_res_stderr=msg,
            old_commit_res_code=1,
            old_commit_res_stdout="",
            old_commit_res_stderr=msg,
        )

    if proc.returncode != 0:
        print(
            f"[quarter_env] Docker run failed for {args.repo_id} "
            f"{commit.new_commit_hash}: {proc.stderr}"
        )
        return None

    try:
        # Take the last non-empty line as the JSON payload.
        lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
        if not lines:
            return None
        data = json.loads(lines[-1])
    except Exception as e:
        print(
            f"[quarter_env] Failed to parse container output for "
            f"{args.repo_id} {commit.new_commit_hash}: {e}"
        )
        return None

    return ExecutionResult(
        repo_name=args.repo_id,
        new_commit_hash=commit.new_commit_hash,
        test_file_codes=list(test_file_codes),
        test_file_names=list(test_file_names),
        test_file_paths=list(test_file_paths),
        setup_res_code=0,
        setup_res_stdout="",
        setup_res_stderr="",
        new_commit_res_code=int(data.get("new_returncode", 0)),
        new_commit_res_stdout=str(data.get("new_stdout", "")),
        new_commit_res_stderr=str(data.get("new_stderr", "")),
        old_commit_res_code=int(data.get("old_returncode", 0)),
        old_commit_res_stdout=str(data.get("old_stdout", "")),
        old_commit_res_stderr=str(data.get("old_stderr", "")),
    )


def setup_venv(temp_repo_dir: Path, repo_name: str):
    """
    Set up a per-commit virtualenv and install dependencies.

    We keep the existing repo-specific install.sh behavior, but augment it
    with a lightweight dependency detector that scans the repository for
    requirements/pyproject files and installs any missing packages into
    the venv. This reduces environment and pytest failures caused by
    missing dependencies.
    """
    # Run the repo-specific install script first (original behavior).
    res = run_subprocess_shell(
        "bash install.sh",
        cwd=temp_repo_dir,
        timeout=1200,
    )

    # Apply any per-profile environment overrides (e.g., quarterly
    # pytest/xdist pins) defined in outputs/env_profiles/{repo}_env_profiles.json.
    profile_extras = load_env_profile_extra_pip_installs(repo_name)
    for dep in profile_extras:
        run_subprocess_shell(
            f".venv/bin/python -m pip install --ignore-installed {dep}",
            cwd=temp_repo_dir,
            timeout=1200,
        )

    # Always layer static, heuristically-detected dependencies on top of
    # whatever install.sh configured, as long as the venv exists.
    detected_extras = detect_repo_dependencies(temp_repo_dir)
    for dep in detected_extras:
        run_subprocess_shell(
            f".venv/bin/python -m pip install --ignore-installed {dep}",
            cwd=temp_repo_dir,
            timeout=1200,
        )

    # If install.sh succeeded, no need for LLM assistance.
    if res.returncode == 0:
        return res

    # When install.sh fails, optionally consult an LLM (if configured) to
    # suggest a minimal set of extra pip packages and re-run install.sh.
    install_log = (res.stdout or "") + "\n" + (res.stderr or "")
    llm_suggestions = suggest_additional_dependencies(
        temp_repo_dir,
        install_log=install_log,
        base_candidates=profile_extras + detected_extras,
    )
    for dep in llm_suggestions:
        run_subprocess_shell(
            f".venv/bin/python -m pip install --ignore-installed {dep}",
            cwd=temp_repo_dir,
            timeout=1200,
        )

    # Re-run install.sh once after applying LLM suggestions.
    res_retry = run_subprocess_shell(
        "bash install.sh",
        cwd=temp_repo_dir,
        timeout=1200,
    )
    return res_retry


def run_test(temp_repo_dir: Path, args: RepoAnalysisTestExtractArgs):
    """
    Run the generated tests for this commit inside the repo's venv.

    We keep the existing `run_tests.sh` contract so that repo-specific
    heuristics (e.g., Pillow/Tornado special runners) continue to work.
    """
    res = run_subprocess_shell(
        "bash run_tests.sh",
        cwd=temp_repo_dir,
        timeout=120,
    )

    return res


def _checkout_commit_with_remote_fetch(
    repo_dir: Path,
    commit_hash: str,
    source_repo_dir: Path,
) -> bool:
    """Checkout `commit_hash`, fetching it from the real upstream if needed.

    We often clone from a local mirror under `outputs/upstream_repos/*` to save
    bandwidth. Those mirrors can be shallow, which means older commits may not
    exist locally and a plain `git checkout <sha>` will fail. In that case, we
    re-point a temporary remote at the mirror's real `remote.origin.url` and
    fetch just the missing commit.
    """
    try:
        subprocess.run(
            ["git", "checkout", commit_hash],
            cwd=repo_dir,
            capture_output=True,
            check=True,
        )
        return True
    except subprocess.CalledProcessError:
        pass

    try:
        remote_url = subprocess.check_output(
            ["git", "-C", source_repo_dir.as_posix(), "config", "--get", "remote.origin.url"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        remote_url = ""

    if not remote_url:
        return False

    subprocess.run(
        ["git", "remote", "remove", "upstream"],
        cwd=repo_dir,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "upstream", remote_url],
        cwd=repo_dir,
        capture_output=True,
        check=False,
    )

    try:
        subprocess.run(
            ["git", "fetch", "--depth", "1", "upstream", commit_hash],
            cwd=repo_dir,
            capture_output=True,
            timeout=120,
            check=True,
        )
        subprocess.run(
            ["git", "checkout", commit_hash],
            cwd=repo_dir,
            capture_output=True,
            check=True,
        )
        return True
    except Exception:
        return False


def _ensure_commit_present(
    repo_dir: Path,
    commit_hash: str,
    source_repo_dir: Path,
) -> bool:
    """Ensure `commit_hash` is present locally, fetching it from upstream if needed."""
    if not commit_hash:
        return True

    try:
        subprocess.run(
            ["git", "rev-parse", "--verify", f"{commit_hash}^{{commit}}"],
            cwd=repo_dir,
            capture_output=True,
            check=True,
        )
        return True
    except subprocess.CalledProcessError:
        pass

    try:
        remote_url = subprocess.check_output(
            ["git", "-C", source_repo_dir.as_posix(), "config", "--get", "remote.origin.url"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        remote_url = ""

    if not remote_url:
        return False

    subprocess.run(
        ["git", "remote", "remove", "upstream"],
        cwd=repo_dir,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "upstream", remote_url],
        cwd=repo_dir,
        capture_output=True,
        check=False,
    )

    try:
        subprocess.run(
            ["git", "fetch", "--depth", "1", "upstream", commit_hash],
            cwd=repo_dir,
            capture_output=True,
            timeout=120,
            check=True,
        )
        subprocess.run(
            ["git", "rev-parse", "--verify", f"{commit_hash}^{{commit}}"],
            cwd=repo_dir,
            capture_output=True,
            check=True,
        )
        return True
    except Exception:
        return False


def test_extractor(fn_args):
    commit: ParsedCommit
    args: RepoAnalysisTestExtractArgs
    commit, args = fn_args

    # Choose an environment profile based on repo and per-commit timestamp.
    # This tag is made available to install.sh via R2EGYM_ENV_PROFILE so
    # that repos can maintain different envs for different time periods
    # (e.g., one per quarter) without rerunning the whole pipeline twice.
    try:
        profile = get_quarter_env_profile(args.repo_id, commit.commit_date)
    except Exception:
        profile = f"{args.repo_id}_default"
    os.environ["R2EGYM_ENV_PROFILE"] = profile

    new_repo_dir = (
        REPOS_DIR
        / args.repo_id
        / f"{args.repo_id}_{commit.new_commit_hash}"
    )
    new_repo_dir.parent.mkdir(parents=True, exist_ok=True)
    if not args.clean_old_runs and os.path.exists(
        new_repo_dir / "execution_result.json"
    ):
        with open(new_repo_dir / "execution_result.json") as f:
            return ExecutionResult(**json.load(f))
    subprocess.run(
        ["rm", "-rf", new_repo_dir.as_posix()],
    )
    subprocess.run(
        [
            "git",
            "clone",
            "--recursive",
            args.repo_dir.as_posix(),
            new_repo_dir.as_posix(),
        ],
        capture_output=True,
        check=True,
    )

    if not _checkout_commit_with_remote_fetch(
        repo_dir=new_repo_dir,
        commit_hash=commit.new_commit_hash,
        source_repo_dir=args.repo_dir,
    ):
        print(f"Failed to checkout {commit.new_commit_hash}")
        return ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=[],
            test_file_names=[],
            setup_res_code=-1000,
            setup_res_stdout="",
            setup_res_stderr="Failed to checkout",
        )

    if not _ensure_commit_present(
        repo_dir=new_repo_dir,
        commit_hash=commit.old_commit_hash,
        source_repo_dir=args.repo_dir,
    ):
        msg = f"Failed to fetch old commit {commit.old_commit_hash}"
        print(msg)
        return ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=[],
            test_file_names=[],
            setup_res_code=-1001,
            setup_res_stdout="",
            setup_res_stderr=msg,
        )
    try:
        subprocess.run(
            ["git", "submodule", "update", "--init", "--recursive"],
            cwd=new_repo_dir,
            capture_output=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        print("Submodule update timed out")
        pass

    install_file = Path(f"src/swenext/install_utils/{args.repo_id}_install.sh")
    if not install_file.exists():
        # Fall back to a generic install script for repos that do not
        # yet have a custom install_utils/<repo>_install.sh.
        install_file = Path("src/swenext/install_utils/generic_install.sh")
    shutil.copy(install_file, new_repo_dir / "install.sh")

    try:
        repo_heuristics(args.repo_id, new_repo_dir)

        all_edited_entities = commit.edited_entities(allow_test_file=True)
        non_test_edit_entities = commit.edited_entities(allow_test_file=False)
        test_edit_entities = all_edited_entities - non_test_edit_entities

        test_file_codes: list[str] = []
        test_file_names: list[str] = []
        old_file_names: list[str] = []
        seen_file_paths = set()
        for entity in test_edit_entities:
            # entity.file_name may be a Path-like object depending on the parser.
            # Always store repo-relative paths as strings in the dataset, but keep
            # filesystem operations using Path.
            entity_path_str = str(entity.file_name)
            file_path = new_repo_dir / entity_path_str
            assert file_path.exists()
            if file_path in seen_file_paths:
                continue
            seen_file_paths.add(file_path)
            with open(file_path, "r") as fp:
                file_content = fp.read()

            test_file_codes.append(file_content)
            test_file_names.append(f"test_{len(seen_file_paths)}.py")
            old_file_names.append(entity_path_str)

        preserve_paths = _env_flag("R2EGYM_PRESERVE_TEST_FILE_PATHS", default=True)
        # Preferred: record original repo-relative locations for these tests.
        test_file_paths: list[str] = [str(p) for p in list(old_file_names)]

        ## TODO: hack since pillow uses unittests with custom nose something :\
        ## TODO: move to heuristics above
        if args.repo_id == "pillow":
            if any(["unittest" in test_code for test_code in test_file_codes]):
                test_cmd = (
                    ".venv/bin/python -W ignore r2e_tests/unittest_custom_runner.py"
                )
                test_file_names.append("unittest_custom_runner.py")
                with open("src/swenext/install_utils/unittest_custom_runner.py") as fp:
                    test_file_codes.append(fp.read())
            else:
                test_cmd = args.tests_cmd
        elif args.repo_id == "tornado":
            test_cmd = ".venv/bin/python -W ignore r2e_tests/tornado_unittest_runner.py"
            test_file_names.append("tornado_unittest_runner.py")
            with open("src/swenext/install_utils/tornado_unittest_runner.py") as fp:
                test_file_codes.append(fp.read())

        elif args.repo_id == "datalad":
            with open("src/swenext/install_utils/datalads_conftest.py") as fp:
                test_file_codes.append(fp.read())
                test_file_names.append("conftest.py")
                old_file_names.append("a/b/c/conftest.py")
            if not preserve_paths:
                for idx in range(len(test_file_codes)):
                    old_file_name_split = str(old_file_names[idx]).split("/")

                    old_file_name_dot = ".".join(old_file_name_split[:-1]) + "."
                    old_file_name_dot_dot = ".".join(old_file_name_split[:-2]) + "."
                    old_file_name_dot_dot_dot = ".".join(old_file_name_split[:-3]) + "."

                    test_file_codes[idx] = (
                        test_file_codes[idx]
                        .replace("from ...", f"from {old_file_name_dot_dot_dot}")
                        .replace("from ..", f"from {old_file_name_dot_dot}")
                        .replace("from .", f"from {old_file_name_dot}")
                    )

            test_cmd = args.tests_cmd
        elif args.repo_id == "aiohttp":
            conftest_path = new_repo_dir / "tests" / "conftest.py"
            if conftest_path.exists():
                with open(conftest_path) as fp:
                    test_file_codes.append(fp.read())
                    test_file_names.append("conftest.py")
                    old_file_names.append("tests/conftest.py")

            with open(
                "src/swenext/install_utils/process_aiohttp_updateasyncio.py"
            ) as fp:
                with open(new_repo_dir / "process_aiohttp_updateasyncio.py", "w") as f:
                    f.write(fp.read())

            test_cmd = args.tests_cmd
        elif args.repo_id == "numpy":
            test_cmd = args.tests_cmd
            for idx in range(len(test_file_codes)):
                ## old nosetest stuff replace
                test_file_codes[idx] = (
                    test_file_codes[idx]
                    .replace("def setup(self)", "def setup_method(self)")
                    .replace("def teardown(self)", "def teardown_method(self)")
                )

                if not preserve_paths:
                    old_file_name_split = str(old_file_names[idx]).split("/")

                    old_file_name_dot = ".".join(old_file_name_split[:-1]) + "."
                    old_file_name_dot_dot = ".".join(old_file_name_split[:-2]) + "."
                    old_file_name_dot_dot_dot = ".".join(old_file_name_split[:-3]) + "."

                    test_file_codes[idx] = (
                        test_file_codes[idx]
                        .replace("from ...", f"from {old_file_name_dot_dot_dot}")
                        .replace("from ..", f"from {old_file_name_dot_dot}")
                        .replace("from .", f"from {old_file_name_dot}")
                    )

        else:
            test_cmd = args.tests_cmd

        with open(new_repo_dir / "run_tests.sh", "w") as f:
            # Keep mapping aligned with test_file_codes/names (synthetic helper
            # files may not have original paths).
            test_file_paths = list(old_file_names)
            if len(test_file_paths) < len(test_file_names):
                test_file_paths.extend([""] * (len(test_file_names) - len(test_file_paths)))
            elif len(test_file_paths) > len(test_file_names):
                test_file_paths = test_file_paths[: len(test_file_names)]
            # ExecutionResult expects strings; guard against Path-like entries.
            test_file_paths = [str(p) for p in test_file_paths]

            script = None
            if preserve_paths and test_cmd == args.tests_cmd:
                script = _build_run_tests_sh_preserve_paths(
                    test_cmd=test_cmd,
                    test_file_names=test_file_names,
                    test_file_paths=test_file_paths,
                )
            f.write(script if script is not None else test_cmd)

        create_tests(new_repo_dir, test_file_codes, test_file_names)

        # Preferred path: shared per-quarter Docker environment. When
        # disabled or unavailable, fall back to the per-commit venv-
        # based setup below.
        if getattr(args, "use_quarter_docker_env", False):
            quarter_result = try_quarter_docker_env(
                commit=commit,
                args=args,
                repo_dir=new_repo_dir,
                test_file_codes=test_file_codes,
                test_file_names=test_file_names,
                test_file_paths=test_file_paths,
            )
            if quarter_result is not None:
                return quarter_result

        # Fallback: use existing venv-based setup.
        setup_res = setup_venv(new_repo_dir, args.repo_id)
        result = ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=test_file_codes,
            test_file_names=test_file_names,
            test_file_paths=test_file_paths,
            setup_res_code=setup_res.returncode,
            setup_res_stdout=setup_res.stdout,
            setup_res_stderr=setup_res.stderr,
        )
        if setup_res.returncode != 0:
            return result

        new_test_res = run_test(new_repo_dir, args)

        result = ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=test_file_codes,
            test_file_names=test_file_names,
            test_file_paths=test_file_paths,
            setup_res_code=setup_res.returncode,
            setup_res_stdout=setup_res.stdout,
            setup_res_stderr=setup_res.stderr,
            new_commit_res_code=new_test_res.returncode,
            new_commit_res_stdout=new_test_res.stdout,
            new_commit_res_stderr=new_test_res.stderr,
        )

        subprocess.run(
            ["git", "checkout", commit.old_commit_hash],
            cwd=new_repo_dir,
            capture_output=True,
            check=True,
        )

        old_test_res = run_test(new_repo_dir, args)

        result = ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=test_file_codes,
            test_file_names=test_file_names,
            test_file_paths=test_file_paths,
            setup_res_code=setup_res.returncode,
            setup_res_stdout=setup_res.stdout,
            setup_res_stderr=setup_res.stderr,
            new_commit_res_code=new_test_res.returncode,
            new_commit_res_stdout=new_test_res.stdout,
            new_commit_res_stderr=new_test_res.stderr,
            old_commit_res_code=old_test_res.returncode,
            old_commit_res_stdout=old_test_res.stdout,
            old_commit_res_stderr=old_test_res.stderr,
        )

        return result
    except Exception as e:
        print(f"Error in commit {commit.new_commit_hash}: {e}")
        return ExecutionResult(
            repo_name=args.repo_id,
            new_commit_hash=commit.new_commit_hash,
            test_file_codes=[],
            test_file_names=[],
            test_file_paths=[],
            setup_res_code=-1000,
            setup_res_stdout="",
            setup_res_stderr=traceback.format_exc(),
        )


def dockerize_commit_result(
    arg: tuple[ParsedCommit, ExecutionResult, RepoAnalysisTestExtractArgs],
):
    commit, result, args = arg
    commit_execution_type, improved_fn_list = result.is_good_exec()

    image_name = None

    # Ensure the per-commit repo directory exists so that downstream
    # tooling can find execution_result.json and related metadata under
    # outputs/repos/<repo>_<commit_hash>/.
    result.new_repo_dir.mkdir(parents=True, exist_ok=True)

    with open(result.new_repo_dir / "execution_result.json", "w") as f:
        f.write(result.model_dump_json(indent=4))
    with open(result.new_repo_dir / "parsed_commit.json", "w") as f:
        f.write(commit.model_dump_json(indent=4))
    modified_files = commit.file_name_list
    with open(result.new_repo_dir / "modified_files.json", "w") as f:
        json.dump(modified_files, f, indent=4)
    modified_entities = commit.edited_entities()
    with open(result.new_repo_dir / "modified_entities.json", "w") as f:
        json.dump(
            [entity.json_summary_dict() for entity in modified_entities], f, indent=4
        )
    try:
        if commit_execution_type == CommitExecutionType.NEW_COMMIT_BETTER:

            repo_comp = repo_component_for_repo_key(args.repo_id)
            local_image = f"local/{repo_comp}_final:{commit.new_commit_hash}"

            # Prefer the Docker Hub naming scheme used by the released dataset:
            #   <namespace>/<repo>-final:<commit>
            # Keep a fallback to legacy "<repo>_final" repositories for older runs.
            remote_candidates = [
                f"{args.docker_remote_prefix}/{repo_comp}-final:{commit.new_commit_hash}",
                f"{args.docker_remote_prefix}/{repo_comp}_final:{commit.new_commit_hash}",
            ]

            # check if docker image already exists on dockerhub
            # if it does and rebuild_dockers is False, reuse it but also
            # tag a local/<repo>_final:<commit> alias so downstream
            # trajectory code can use the local prefix.
            pulled = None
            if not args.rebuild_dockers:
                for remote_image in remote_candidates:
                    res = subprocess.run(
                        ["docker", "pull", remote_image],
                        capture_output=True,
                    )
                    if res.returncode == 0:
                        pulled = remote_image
                        break

            if pulled is not None:
                print(f"Image already exists for {commit.new_commit_hash}")
                try:
                    subprocess.run(
                        ["docker", "tag", pulled, local_image],
                        capture_output=True,
                        check=False,
                    )
                except Exception as tag_exc:
                    print(
                        f"Warning: failed to tag local alias for {pulled}: {tag_exc}"
                    )
                image_name = local_image
            else:
                # find . -name '*.pyc' -delete
                subprocess.run(
                    ["find", ".", "-name", "*.pyc", "-delete"],
                    cwd=result.new_repo_dir,
                    capture_output=True,
                    check=True,
                )
                # find . -name '__pycache__' -exec rm -rf {} +
                subprocess.run(
                    [
                        "find",
                        ".",
                        "-name",
                        "__pycache__",
                        "-exec",
                        "rm",
                        "-rf",
                        "{}",
                        "+",
                    ],
                    cwd=result.new_repo_dir,
                    capture_output=True,
                    check=True,
                )
                raw_do_llm = (
                    os.environ.get("R2EGYM_SYN_ISSUE_DO_LLM_IN_EXTRACT")
                    if os.environ.get("R2EGYM_SYN_ISSUE_DO_LLM_IN_EXTRACT") is not None
                    else os.environ.get("R2EGYM_SYN_ISSUE_DO_LLM")
                )
                raw_do_llm = (raw_do_llm or "").strip().lower()
                do_llm = raw_do_llm in ("1", "true", "yes", "y")
                prompt, model_output, syn_issue = build_syn_issue(
                    commit, result, args, do_llm=do_llm
                )
                if model_output == "-1":
                    return commit_execution_type, image_name
                print(syn_issue)

                with open(result.new_repo_dir / "syn_issue.json", "w") as f:
                    dump = {
                        "model_output": model_output,
                        "syn_issue": syn_issue,
                        "prompt": prompt,
                    }
                    json.dump(dump, f, indent=4)

                # Prefer a repo-specific base Dockerfile template when
                # available; otherwise, fall back to a generic profile-
                # aware Dockerfile derived from this commit's quarter
                # environment configuration.
                dockerfile_path = Path(args.parameterized_dockerfile)
                if dockerfile_path.exists():
                    dockerfile_content = dockerfile_path.read_text(encoding="utf-8")
                else:
                    profile, extras = _compute_profile_and_extras(
                        args.repo_id, commit
                    )
                    dockerfile_content = _render_profile_based_dockerfile(
                        args.repo_id, profile, extras
                    )

                with open(result.new_repo_dir / "Dockerfile", "w") as f:
                    f.write(dockerfile_content)

                list_files_path = Path("tests/gym_environment/env2_utils/list_files.py")
                read_file_path = Path("tests/gym_environment/env2_utils/read_file.py")

                # with open(result.new_repo_dir / "list_files.py", "w") as f:
                #     f.write(list_files_path.read_text())

                # with open(result.new_repo_dir / "read_file.py", "w") as f:
                #     f.write(read_file_path.read_text())

                with open(result.new_repo_dir / "expected_test_output.json", "w") as f:
                    json.dump(result.new_commit_log_parse, f, indent=4)

                if args.build_dockers:
                    remote_image = remote_candidates[0]

                    print(f"Building docker image for {commit.new_commit_hash}")
                    res = run_subprocess_shell(
                        f'docker build --memory 1000000000  -t {remote_image} . --build-arg OLD_COMMIT="{commit.old_commit_hash}"',
                        capture_output=True,
                        cwd=result.new_repo_dir,
                        timeout=1200,
                    )
                    if res.returncode != 0:
                        print(res.stdout)
                        print(res.stderr)
                    else:
                        # Always tag a local alias matching the dataset convention.
                        try:
                            subprocess.run(
                                ["docker", "tag", remote_image, local_image],
                                capture_output=True,
                                check=False,
                            )
                        except Exception as tag_exc:
                            print(
                                f"Warning: failed to tag local alias for {remote_image}: {tag_exc}"
                            )

                        if args.push_dockers:
                            print(f"Pushing docker image for {commit.new_commit_hash}")
                            subprocess.run(
                                ["docker", "push", remote_image],
                                capture_output=True,
                                check=True,
                            )

                        image_name = local_image

                with open(
                    f"{args.test_data_dir}/{result.new_commit_hash}.json", "w"
                ) as f:
                    f.write(result.model_dump_json(indent=4))
        # Optionally shrink the per-commit repo directory to save disk space.
        # We keep only the JSON metadata files and remove heavy directories
        # such as .git, .venv, __pycache__, and r2e_tests.
        if args.shrink_repo_dirs:
            try:
                for name in [".git", ".venv", "venv", "r2e_tests", "__pycache__"]:
                    target = result.new_repo_dir / name
                    if target.is_dir():
                        shutil.rmtree(target, ignore_errors=True)
                # Also drop stray __pycache__ directories anywhere under the repo.
                if result.new_repo_dir.exists():
                    for path in result.new_repo_dir.rglob("__pycache__"):
                        if path.is_dir():
                            shutil.rmtree(path, ignore_errors=True)
            except Exception as cleanup_exc:
                print(
                    f"Warning: failed to shrink repo dir {result.new_repo_dir}: {cleanup_exc}"
                )

        return commit_execution_type, image_name
    except Exception as e:
        print(f"Error in dockerizing commit {commit.new_commit_hash}: {e}")
        import traceback

        traceback.print_exc()
        return commit_execution_type, image_name


def main(args: RepoAnalysisTestExtractArgs):
    commits = load_commits(args)
    stats = Counter()
    image_names: list[str] = []

    all_args = [(commit, args) for commit in commits]

    num_chunks = math.ceil(len(all_args) / args.chunk_size)

    for i in range(args.start_chunk, num_chunks):
        print(f"Processing chunk {i + 1}/{num_chunks}")
        sub_args = all_args[i * args.chunk_size : (i + 1) * args.chunk_size]
        sub_commits = commits[i * args.chunk_size : (i + 1) * args.chunk_size]
        with Pool(args.n_cpus) as p:
            results = list(
                tqdm.tqdm(p.imap(test_extractor, sub_args), total=len(sub_args))
            )

        arg_list = list(zip(sub_commits, results, [args] * len(sub_commits)))

        with Pool(args.n_cpus_docker) as p:
            results = list(
                tqdm.tqdm(
                    p.imap(dockerize_commit_result, arg_list), total=len(arg_list)
                )
            )
        for res in results:
            exec_type, image_name = res
            stats[exec_type] += 1

            if image_name is not None:
                image_names.append(image_name)

        ## cleanup dockers for space
        if args.cleanup_dockers:
            # docker system prune -a
            subprocess.run(
                ["docker", "system", "prune", "-a", "-f"],
                capture_output=True,
                check=True,
            )

    # Print a compact summary once, after all chunks have been processed,
    # to avoid interleaving detailed stats with tqdm progress output.
    print(f"Final execution stats: {stats}")
    if image_names:
        print(f"Built/updated {len(image_names)} docker images")


if __name__ == "__main__":
    repo_analysis_args: RepoAnalysisTestExtractArgs = fire.Fire(
        RepoAnalysisTestExtractArgs
    )
    main(repo_analysis_args)
