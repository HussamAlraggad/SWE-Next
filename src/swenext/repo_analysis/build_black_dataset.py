import base64
import io
import json
import re
import tarfile
from pathlib import Path

from swenext.commit_models.diff_classes import ParsedCommit
from swenext.docker_ref_utils import repo_component_for_repo_key
from swenext.repo_analysis.execution_result_analysis import ExecutionResult
from swenext.repo_analysis.build_syn_issue import get_prompt
from swenext.repo_analysis.constants import LOCAL_COMMIT_DATA_ROOT
from r2e.paths import REPOS_DIR, REPO_DATASETS_DIR


def _normalize_github_origin(url: str) -> str:
    url = (url or "").strip()
    url = re.sub(r"\.git$", "", url)
    for pre in (
        "git@github.com:",
        "ssh://git@github.com/",
        "https://github.com/",
        "http://github.com/",
    ):
        if url.startswith(pre):
            return url[len(pre) :]
    return ""


def _try_get_upstream_repo_slug(repo_name: str) -> str:
    """
    Best-effort: map a local upstream directory name to its GitHub "owner/repo" slug
    by reading outputs/upstream_repos/<repo_name>/.git/config.
    """
    upstream_dir = Path("outputs") / "upstream_repos" / repo_name
    if not (upstream_dir / ".git").is_dir():
        return ""
    try:
        import subprocess

        origin = subprocess.check_output(
            ["git", "-C", str(upstream_dir), "config", "--get", "remote.origin.url"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return _normalize_github_origin(origin)
    except Exception:
        return ""


def _get_repo_slug(repo_name: str) -> str:
    """
    Map a short repo_name like "black" to the full SWE-Bench-style
    "owner/repo" slug (e.g., "psf/black") when possible.

    Falls back to returning repo_name unchanged if the mapping is
    unavailable or repo_name is unknown.
    """
    try:
        from swenext.repo_analysis.store_repo_prs import REPO_SLUGS
        from swenext.repo_analysis.repo_analysis_args import RepoName

        owner, repo = REPO_SLUGS[RepoName(repo_name)]
        return f"{owner}/{repo}"
    except Exception:
        slug = _try_get_upstream_repo_slug(repo_name)
        return slug or repo_name


def _extract_env_profile(dockerfile_text: str) -> str:
    m = re.search(r"\bR2EGYM_ENV_PROFILE=([A-Za-z0-9_.-]+)", dockerfile_text or "")
    if not m:
        return ""
    return m.group(1).strip()


def _extract_from_image(dockerfile_text: str) -> str:
    m = re.search(r"(?im)^\s*FROM\s+([^\s]+)", dockerfile_text or "")
    if not m:
        return ""
    return m.group(1).strip()


def _strip_quarter_env_dockerfile(quarter_text: str) -> str:
    """
    Turn outputs/env_docker/<repo>/<profile>/Dockerfile into a reusable stage body:
    - drop leading FROM line (we'll provide our own stage FROM)
    - drop CMD lines
    """
    lines: list[str] = []
    for raw in (quarter_text or "").splitlines():
        line = raw.rstrip("\n")
        if line.startswith("FROM "):
            continue
        if line.startswith("CMD "):
            continue
        # Internal-only plumbing: downstream users should not need to know about
        # our env-profile mechanism.
        if "R2EGYM_ENV_PROFILE" in line:
            continue
        # Avoid depending on external installers in release Dockerfiles.
        if "astral.sh/uv/install.sh" in line:
            continue
        lines.append(line)
    return "\n".join(lines).strip() + "\n"


def _merge_pip_installs_from_env_profile(profile_cfg: dict) -> list[str]:
    pip_installs = profile_cfg.get("pip_installs")
    extra_pip_installs = profile_cfg.get("extra_pip_installs")
    merged: list[str] = []
    if isinstance(pip_installs, list):
        merged.extend([x for x in pip_installs if isinstance(x, str) and x.strip()])
    if isinstance(extra_pip_installs, list):
        merged.extend([x for x in extra_pip_installs if isinstance(x, str) and x.strip()])
    return merged


def _render_quarter_env_dockerfile_from_env_profile(
    *,
    python_base_image: str,
    pip_installs: list[str],
    apt_packages: list[str] | None = None,
) -> str:
    """
    Best-effort quarter-env Dockerfile synthesized from outputs/env_profiles.
    This keeps pr.jsonl self-contained even when outputs/env_docker/<repo>/<profile>/Dockerfile
    is missing.
    """
    apt = [x for x in (apt_packages or []) if isinstance(x, str) and x.strip()]
    if not apt:
        apt = ["git", "build-essential"]

    final_pip = [x for x in (pip_installs or []) if isinstance(x, str) and x.strip()]
    has_pytest = any((x or "").strip().lower().startswith("pytest") for x in final_pip)
    if not has_pytest:
        final_pip.extend(["pytest", "pytest-xdist"])

    quoted = " ".join(json.dumps(x) for x in final_pip)

    lines: list[str] = [
        f"FROM {python_base_image}",
        "",
        "ENV DEBIAN_FRONTEND=noninteractive \\",
        "    PYTHONUNBUFFERED=1 \\",
        "    PIP_DISABLE_PIP_VERSION_CHECK=1",
        "",
        "RUN apt-get update \\",
        f" && apt-get install -y --no-install-recommends {' '.join(apt)} \\",
        " && rm -rf /var/lib/apt/lists/*",
        "",
        "WORKDIR /env",
        "RUN python -m venv /env/.venv \\",
        " && /env/.venv/bin/python -m pip install --upgrade pip",
    ]
    if final_pip:
        lines.extend(
            [
                "",
                "# Install pip dependencies into the shared venv",
                f"RUN /env/.venv/bin/python -m pip install --no-cache-dir --ignore-installed {quoted}",
            ]
        )
    lines.extend(["", "WORKDIR /workspace", 'CMD ["bash"]', ""])
    return "\n".join(lines)


def _load_env_profile_cfg(repo_name: str, profile: str) -> dict:
    cfg_path = Path("outputs") / "env_profiles" / f"{repo_name}_env_profiles.json"
    if not cfg_path.is_file():
        return {}
    try:
        obj = json.loads(cfg_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    cfg = obj.get(profile) or {}
    return cfg if isinstance(cfg, dict) else {}


def _encode_r2e_tests_tar_b64(execution_result: ExecutionResult) -> str:
    names = getattr(execution_result, "test_file_names", None) or []
    codes = getattr(execution_result, "test_file_codes", None) or []
    if not (
        isinstance(names, list)
        and isinstance(codes, list)
        and len(names) == len(codes)
        and all(isinstance(x, str) for x in names)
        and all(isinstance(x, str) for x in codes)
    ):
        return ""

    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w:gz") as tf:
        init = tarfile.TarInfo("r2e_tests/__init__.py")
        init_bytes = b""
        init.size = len(init_bytes)
        tf.addfile(init, io.BytesIO(init_bytes))
        for name, code in zip(names, codes):
            safe = name.strip().lstrip("/").replace("..", "_")
            if not safe:
                continue
            path = f"r2e_tests/{safe}"
            data = code.encode("utf-8")
            ti = tarfile.TarInfo(path)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return base64.b64encode(bio.getvalue()).decode("ascii")


def _read_syn_issue(repo_dir: Path) -> str:
    p = repo_dir / "syn_issue.json"
    if not p.is_file():
        return ""
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        v = obj.get("syn_issue")
        return v if isinstance(v, str) else ""
    except Exception:
        return ""


def _render_portable_instance_dockerfile(
    *,
    repo_slug: str,
    base_commit: str,
    quarter_env_dockerfile: str,
    r2e_tests_b64: str,
) -> str:
    """
    Self-contained Dockerfile:
    - builds a quarter-env venv (from recorded quarter-env Dockerfile when available)
    - shallow-fetches base_commit from GitHub
    - embeds r2e_tests for this instance
    """
    repo_url = f"https://github.com/{repo_slug}.git" if "/" in repo_slug else ""

    quarter_body = _strip_quarter_env_dockerfile(quarter_env_dockerfile)
    if not quarter_body.strip():
        quarter_body = "\n".join(
            [
                "ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1",
                "RUN apt-get update \\",
                " && apt-get install -y --no-install-recommends git build-essential \\",
                " && rm -rf /var/lib/apt/lists/*",
                "RUN python -m venv /env/.venv && /env/.venv/bin/python -m pip install --upgrade pip",
                "WORKDIR /workspace",
            ]
        ) + "\n"

    base_image = _extract_from_image(quarter_env_dockerfile) or "python:3.11-slim"
    return "\n".join(
        [
            "# syntax=docker/dockerfile:1",
            "",
            f"FROM {base_image}",
            "",
            quarter_body.rstrip("\n"),
            "",
            "WORKDIR /workspace",
            "",
            "RUN rm -rf /workspace/* /workspace/.[!.]* /workspace/..?* 2>/dev/null || true",
            f"RUN git init && git remote add origin {repo_url!r} && git fetch --depth 1 origin {base_commit} && git checkout FETCH_HEAD",
            "",
            "RUN if [ -d /env/.venv ] && [ ! -e /workspace/.venv ]; then ln -s /env/.venv /workspace/.venv 2>/dev/null || true; fi",
            "",
            "RUN python - <<'PY'\n"
            "import base64, io, tarfile\n"
            "from pathlib import Path\n"
            f"b64 = {r2e_tests_b64!r}\n"
            "data = base64.b64decode(b64.encode('ascii')) if b64 else b''\n"
            "if data:\n"
            "    tf = tarfile.open(fileobj=io.BytesIO(data), mode='r:gz')\n"
            "    base = Path('/workspace').resolve()\n"
            "    members = tf.getmembers()\n"
            "    for m in members:\n"
            "        name = (m.name or '').lstrip('/')\n"
            "        parts = Path(name).parts\n"
            "        if not name or '..' in parts:\n"
            "            raise ValueError(f'unsafe tar member: {m.name!r}')\n"
            "        if m.islnk() or m.issym():\n"
            "            raise ValueError(f'refusing to extract symlink: {m.name!r}')\n"
            "        dest = (base / name).resolve()\n"
            "        if base not in dest.parents and dest != base:\n"
            "            raise ValueError(f'path traversal in tar member: {m.name!r}')\n"
            "    tf.extractall(path=str(base), members=members)\n"
            "    tf.close()\n"
            "PY",
            "",
            "RUN ln -s /workspace /testbed 2>/dev/null || true",
            "WORKDIR /testbed",
            "",
            "RUN printf '%s\\n' \"PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONWARNINGS='ignore::UserWarning,ignore::SyntaxWarning' .venv/bin/python -W ignore -m pytest -rA r2e_tests\" > /workspace/run_tests.sh && chmod +x /workspace/run_tests.sh",
            "",
            'CMD ["bash"]',
            "",
        ]
    )


def build_black_dataset(
    repo_name: str = "black",
    commit_data_dir: str | Path = LOCAL_COMMIT_DATA_ROOT / "black",
    repos_dir: str | Path = REPOS_DIR,
    output_path: str | Path = "outputs/repo_datasets/black.jsonl",
    swebench_format: bool = False,
    write_metadata_sidecar: bool = True,
) -> None:
    commit_data_dir = Path(commit_data_dir)
    repos_dir = Path(repos_dir)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", encoding="utf-8") as outf:
        for commit_file in sorted(commit_data_dir.glob("*.json")):
            commit_hash = commit_file.stem
            # Prefer the new grouped layout: outputs/repos/<repo>/<repo>_<commit>/
            repo_dir = Path(repos_dir) / repo_name / f"{repo_name}_{commit_hash}"
            if not repo_dir.exists():
                # Fallback to legacy flat layout: outputs/repos/<repo>_<commit>/
                repo_dir = Path(repos_dir) / f"{repo_name}_{commit_hash}"
            exec_file = repo_dir / "execution_result.json"

            if not exec_file.exists():
                continue

            with commit_file.open("r", encoding="utf-8") as f:
                parsed_commit = ParsedCommit(**json.load(f))

            with exec_file.open("r", encoding="utf-8") as f:
                execution_result = ExecutionResult(**json.load(f))

            # Require both old and new runs to exist
            if (
                execution_result.new_commit_res_stdout is None
                or execution_result.old_commit_res_stdout is None
            ):
                continue

            # Compact encoding to keep per-row size manageable
            expected_output = json.dumps(
                execution_result.new_commit_log_parse, separators=(",", ":")
            )

            prompt = get_prompt(parsed_commit, execution_result)

            # Approximate relevant files as all non-test edited files
            non_test_files = [
                fd.path for fd in parsed_commit.file_diffs if not fd.is_test_file
            ]

            docker_image = f"local/{repo_component_for_repo_key(repo_name)}_final:{commit_hash}"

            if not swebench_format:
                # Original R2E-Gym repo-dataset row format
                row = {
                    "repo_name": repo_name,
                    "docker_image": docker_image,
                    "commit_hash": commit_hash,
                    # Use compact JSON to reduce dataset size.
                    "parsed_commit_content": parsed_commit.model_dump_json(),
                    "execution_result_content": execution_result.model_dump_json(),
                    "modified_files": parsed_commit.file_name_list,
                    "modified_entity_summaries": [
                        entity.json_summary_dict()
                        for entity in parsed_commit.edited_entities()
                    ],
                    "relevant_files": non_test_files,
                    "num_non_test_files": parsed_commit.num_non_test_files,
                    "num_non_test_func_methods": parsed_commit.num_function_entities(
                        False
                    )
                    + parsed_commit.num_class_entities(False),
                    "num_non_test_lines": parsed_commit.num_non_test_edited_lines,
                    "prompt": prompt,
                    "problem_statement": "",
                    "expected_output_json": expected_output,
                }
            else:
                # SWE-bench-style instance format with heavy fields moved to a
                # separate metadata file to keep the main JSONL lightweight.
                old_map = execution_result.old_commit_log_parse
                new_map = execution_result.new_commit_log_parse

                fail_to_pass: list[str] = []
                pass_to_pass: list[str] = []
                for test_name, old_status in old_map.items():
                    new_status = new_map.get(test_name)
                    if new_status is None:
                        continue
                    if old_status == "PASSED" and new_status == "PASSED":
                        pass_to_pass.append(test_name)
                    elif old_status != "PASSED" and new_status == "PASSED":
                        fail_to_pass.append(test_name)

                repo_slug = _get_repo_slug(repo_name)
                instance_id = f"{repo_slug.replace('/', '__')}-{commit_hash}"

                # Portable build recipe (Dockerfile) for this instance.
                env_profile = ""
                quarter_env_dockerfile = ""
                try:
                    df_path = repo_dir / "Dockerfile"
                    if df_path.is_file():
                        env_profile = _extract_env_profile(
                            df_path.read_text(encoding="utf-8", errors="ignore")
                        )
                except Exception:
                    env_profile = ""
                    quarter_env_dockerfile = ""

                # Prefer deterministic profile selection from the commit date.
                # (The per-commit Dockerfile may still contain internal env-profile hints,
                # but releases should not depend on those details.)
                if getattr(parsed_commit, "commit_date", None):
                    try:
                        from swenext.repo_analysis.env_profile import get_quarter_env_profile

                        derived = get_quarter_env_profile(repo_name, parsed_commit.commit_date)
                        if isinstance(derived, str) and derived.strip():
                            env_profile = derived.strip()
                    except Exception:
                        pass

                if env_profile:
                    cfg = _load_env_profile_cfg(repo_name, env_profile)
                    pip_installs = _merge_pip_installs_from_env_profile(cfg)
                    python_base = cfg.get("python_base_image")
                    if not isinstance(python_base, str) or not python_base.strip():
                        python_base = "python:3.11-slim"
                    apt_packages = cfg.get("apt_packages")
                    apt = (
                        [x for x in apt_packages if isinstance(x, str) and x.strip()]
                        if isinstance(apt_packages, list)
                        else None
                    )
                    if pip_installs:
                        quarter_env_dockerfile = _render_quarter_env_dockerfile_from_env_profile(
                            python_base_image=python_base.strip(),
                            pip_installs=pip_installs,
                            apt_packages=apt,
                        )

                if not quarter_env_dockerfile.strip() and env_profile:
                    qdf_path = (
                        Path("outputs")
                        / "env_docker"
                        / repo_name
                        / env_profile
                        / "Dockerfile"
                    )
                    if qdf_path.is_file():
                        quarter_env_dockerfile = qdf_path.read_text(
                            encoding="utf-8", errors="ignore"
                        )

                syn_issue = _read_syn_issue(repo_dir)
                r2e_tests_b64 = _encode_r2e_tests_tar_b64(execution_result)
                dockerfile_recipe = ""
                if "/" in repo_slug and parsed_commit.old_commit_hash:
                    dockerfile_recipe = _render_portable_instance_dockerfile(
                        repo_slug=repo_slug,
                        base_commit=parsed_commit.old_commit_hash,
                        quarter_env_dockerfile=quarter_env_dockerfile,
                        r2e_tests_b64=r2e_tests_b64,
                    )

                meta = {
                    "repo_name": repo_name,
                    "commit_hash": commit_hash,
                    "parsed_commit_content": parsed_commit.model_dump_json(),
                    "execution_result_content": execution_result.model_dump_json(),
                    "modified_files": parsed_commit.file_name_list,
                    "modified_entity_summaries": [
                        entity.json_summary_dict()
                        for entity in parsed_commit.edited_entities()
                    ],
                    "relevant_files": non_test_files,
                    "num_non_test_files": parsed_commit.num_non_test_files,
                    "num_non_test_func_methods": parsed_commit.num_function_entities(
                        False
                    )
                    + parsed_commit.num_class_entities(False),
                    "num_non_test_lines": parsed_commit.num_non_test_edited_lines,
                    "expected_output_json": expected_output,
                    # Preserve any commit-level metadata, such as PR info.
                    "commit_metadata": getattr(parsed_commit, "metadata", {}),
                }

                row = {
                    # SWE-bench core fields
                    "repo": repo_slug,
                    "instance_id": instance_id,
                    "base_commit": parsed_commit.old_commit_hash,
                    "patch": parsed_commit.get_patch(
                        test_file=False, non_test_file=True, only_python=True
                    ),
                    "test_patch": parsed_commit.get_patch(
                        test_file=True, non_test_file=False, only_python=True
                    ),
                    "problem_statement": syn_issue,
                    "hints_text": "",
                    "created_at": parsed_commit.commit_date.isoformat()
                    if getattr(parsed_commit, "commit_date", None)
                    else "",
                    "version": str(
                        getattr(parsed_commit, "metadata", {}).get("version", "")
                    ),
                    "FAIL_TO_PASS": fail_to_pass,
                    "PASS_TO_PASS": pass_to_pass,
                    "environment_setup_commit": parsed_commit.old_commit_hash,
                    "difficulty": "",
                    # Extra fields we explicitly keep at top level
                    "repo_name": repo_name,
                    "commit_hash": commit_hash,
                    "docker_image": docker_image,
                    "prompt": prompt,
                    # Self-contained build recipe for docker_image (clone+checkout+embed tests).
                    "dockerfile": dockerfile_recipe,
                }

                if write_metadata_sidecar:
                    meta_root = REPO_DATASETS_DIR / "meta" / repo_name
                    meta_root.mkdir(parents=True, exist_ok=True)
                    meta_path = meta_root / f"{commit_hash}.json"
                    with meta_path.open("w", encoding="utf-8") as mf:
                        json.dump(meta, mf, ensure_ascii=False)
                    row["metadata_path"] = str(meta_path.relative_to(REPO_DATASETS_DIR))
                else:
                    row["parsed_commit_content"] = meta["parsed_commit_content"]
                    row["execution_result_content"] = meta["execution_result_content"]
                    row["expected_output_json"] = meta["expected_output_json"]

            outf.write(json.dumps(row, ensure_ascii=False))
            outf.write("\n")


if __name__ == "__main__":
    build_black_dataset()
