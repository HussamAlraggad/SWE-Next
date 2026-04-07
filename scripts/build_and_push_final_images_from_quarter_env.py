#!/usr/bin/env python3
"""
Build (and optionally push) per-commit "final" docker images using a shared
quarter-env image as the base.

This is intended as a more reliable alternative to rebuilding per-commit images
from scratch (install.sh + pip builds), especially when you already have:
  - per-commit repo snapshots under outputs/repos/<repo>/<repo>_<commit>/
  - per-quarter env docker contexts under outputs/env_docker/<repo>/<profile>/

For each selected entry, this script:
  1) Ensures the quarter-env image exists (builds it if missing).
  2) Creates a temporary build context by copying the repo snapshot and (if
     needed) reconstructing r2e_tests from execution_result.json.
  3) Builds an image that:
       - FROM <quarter-env image>
       - COPY repo snapshot into /workspace
       - symlinks /workspace/.venv -> /env/.venv
  4) Optionally pushes to Docker Hub (docker push).

Example (apprise):
  python scripts/build_and_push_final_images_from_quarter_env.py \
    --repo-name apprise \
    --dockerhub-repo lllqaq/apprise-final \
    --max-k 5 \
    --push
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from docker_ref_utils import repo_component_for_repo_key


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_repo_dotenv(repo_root: Path) -> None:
    env_path = repo_root / ".env"
    if not env_path.is_file():
        return
    try:
        text = env_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key or key in os.environ:
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        os.environ[key] = val


def _default_dockerhub_repo(repo_name: str) -> str:
    namespace = (os.environ.get("DOCKERHUB_NAMESPACE") or os.environ.get("DOCKERHUB_USERNAME") or "").strip()
    if not namespace:
        return ""
    # Keep legacy mapping unless it's invalid for Docker references.
    try:
        from scripts.docker_ref_utils import dockerhub_repo_for_repo_key
    except Exception:
        from docker_ref_utils import dockerhub_repo_for_repo_key
    return dockerhub_repo_for_repo_key(namespace=namespace, repo_key=repo_name, suffix="-final")


def _ensure_dockerhub_repo(full_repo: str, *, description: str = "") -> None:
    """
    Ensure Docker Hub repository exists by calling scripts/dockerhub_ensure_repo.py.
    """
    full_repo = (full_repo or "").strip()
    if not full_repo or "/" not in full_repo:
        raise SystemExit(f"invalid dockerhub repo: {full_repo!r} (expected <namespace>/<repo>)")
    namespace, repo = full_repo.split("/", 1)
    cmd = [
        sys.executable,
        "scripts/dockerhub_ensure_repo.py",
        "--namespace",
        namespace,
        "--repo",
        repo,
        "--description",
        description,
    ]
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if proc.returncode != 0:
        raise SystemExit(
            "failed to ensure dockerhub repo exists; "
            f"cmd={cmd!r}\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )


def _docker_login_from_env() -> None:
    """
    Best-effort Docker CLI login for `docker push`.

    Requires DOCKERHUB_USERNAME and DOCKERHUB_TOKEN in env.
    """
    username = (os.environ.get("DOCKERHUB_USERNAME") or "").strip()
    token = (os.environ.get("DOCKERHUB_TOKEN") or "").strip()
    if not username or not token:
        raise SystemExit("Missing DOCKERHUB_USERNAME/DOCKERHUB_TOKEN env vars (needed for docker push).")
    proc = subprocess.run(
        ["docker", "login", "--username", username, "--password-stdin"],
        input=token,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise SystemExit(f"docker login failed\nstdout={proc.stdout}\nstderr={proc.stderr}")


def _repo_dir_for_commit(repo_name: str, commit_hash: str) -> Path | None:
    new_layout = Path("outputs") / "repos" / repo_name / f"{repo_name}_{commit_hash}"
    if new_layout.is_dir():
        return new_layout
    legacy = Path("outputs") / "repos" / f"{repo_name}_{commit_hash}"
    if legacy.is_dir():
        return legacy
    return None


def _iter_new_commit_better_from_exec_summary(exec_summary_path: Path) -> list[str]:
    commits: list[str] = []
    for line in exec_summary_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("exec_type") != "NEW_COMMIT_BETTER":
            continue
        commit = r.get("new_commit_hash")
        if isinstance(commit, str) and commit:
            commits.append(commit)
    # Preserve order but de-duplicate
    seen: set[str] = set()
    out: list[str] = []
    for c in commits:
        if c in seen:
            continue
        seen.add(c)
        out.append(c)
    return out


def _docker_image_exists(image: str) -> bool:
    return (
        subprocess.run(
            ["docker", "image", "inspect", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _remote_manifest_exists(image: str) -> tuple[bool, str]:
    """
    Check whether an image tag exists on the registry (without pulling layers).
    Returns (exists, err_snippet).
    """
    proc = subprocess.run(
        ["docker", "manifest", "inspect", image],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode == 0:
        return True, ""
    return False, (proc.stderr or "").strip()[:500]


def _extract_env_profile(dockerfile_text: str) -> str | None:
    m = re.search(r"R2EGYM_ENV_PROFILE(?:=|\s+)([A-Za-z0-9_.-]+)", dockerfile_text)
    return m.group(1) if m else None


def _quarter_env_image_candidates(repo_name: str, profile: str) -> list[str]:
    # Legacy tag (what older runs likely used)
    legacy = f"r2egym-{repo_name}-{profile}-quarter-env".lower()
    # Sanitized tag: safe even when repo/profile contain invalid docker ref sequences (e.g. '-_')
    safe_repo = repo_component_for_repo_key(repo_name)
    safe_profile = repo_component_for_repo_key(profile)
    safe = f"r2egym-{safe_repo}-{safe_profile}-quarter-env"
    out: list[str] = []
    for t in [legacy, safe]:
        if t and t not in out:
            out.append(t)
    return out


def _ensure_quarter_env_image(repo_name: str, profile: str, *, build_missing: bool, no_cache: bool) -> str | None:
    tags = _quarter_env_image_candidates(repo_name, profile)
    for image_tag in tags:
        if _docker_image_exists(image_tag):
            return image_tag
    if not build_missing:
        return None

    build_dir = Path("outputs") / "env_docker" / repo_name / profile
    dockerfile_path = build_dir / "Dockerfile"
    if not dockerfile_path.is_file():
        return None

    # Build using the sanitized tag to avoid invalid reference format.
    image_tag = tags[-1]
    cmd = ["docker", "build", "-t", image_tag]
    if no_cache:
        cmd.append("--no-cache")
    cmd.append(build_dir.as_posix())
    print(f"[quarter-env] building {image_tag} from {build_dir}")
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if proc.returncode != 0:
        print(f"[quarter-env] build failed for {image_tag}")
        if proc.stdout:
            print(proc.stdout)
        if proc.stderr:
            print(proc.stderr)
        return None
    return image_tag


def _reconstruct_r2e_tests(repo_dir: Path, ctx_dir: Path) -> None:
    """
    If ctx_dir/r2e_tests is missing, reconstruct it from execution_result.json
    (test_file_codes/test_file_names).
    """
    tests_dir = ctx_dir / "r2e_tests"
    if tests_dir.is_dir():
        return

    exec_result_path = repo_dir / "execution_result.json"
    if not exec_result_path.is_file():
        return

    try:
        er = _read_json(exec_result_path)
    except Exception:
        return
    if not isinstance(er, dict):
        return
    codes = er.get("test_file_codes")
    names = er.get("test_file_names")
    if (
        not isinstance(codes, list)
        or not isinstance(names, list)
        or len(codes) != len(names)
        or not all(isinstance(x, str) for x in codes)
        or not all(isinstance(x, str) for x in names)
    ):
        return

    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "__init__.py").write_text("", encoding="utf-8")
    for code, name in zip(codes, names):
        (tests_dir / name).write_text(code, encoding="utf-8")


def _copy_repo_snapshot_to_context(repo_dir: Path, ctx_dir: Path) -> None:
    """
    Copy the per-commit repo snapshot into ctx_dir without mutating outputs/repos.
    """
    ignore = shutil.ignore_patterns(
        ".git",
        # IMPORTANT: do not copy upstream .dockerignore into the build context.
        # Many repos exclude `tests/` (and other needed fixtures) there, which
        # would make our final images unable to run the extracted tests.
        ".dockerignore",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
    )
    copy_errors: list[tuple[str, str]] = []

    def _best_effort_copy2(src: str, dst: str, *, follow_symlinks: bool = True) -> str:
        try:
            return shutil.copy2(src, dst, follow_symlinks=follow_symlinks)
        except (FileNotFoundError, PermissionError, OSError) as e:
            copy_errors.append((src, f"{type(e).__name__}: {e}"))
            return dst

    shutil.copytree(
        repo_dir,
        ctx_dir,
        dirs_exist_ok=True,
        ignore=ignore,
        copy_function=_best_effort_copy2,
        symlinks=True,
        ignore_dangling_symlinks=True,
    )
    # Safety: if a .dockerignore still made it into ctx_dir (e.g., via a rename),
    # remove it so Docker doesn't silently drop required test files.
    try:
        (ctx_dir / ".dockerignore").unlink(missing_ok=True)  # type: ignore[arg-type]
    except Exception:
        try:
            if (ctx_dir / ".dockerignore").exists():
                (ctx_dir / ".dockerignore").unlink()
        except Exception:
            pass
    if copy_errors:
        example_src, example_err = copy_errors[0]
        print(
            f"[warn] snapshot copy had {len(copy_errors)} error(s); proceeding anyway. "
            f"example={example_src} ({example_err})"
        )


def _build_final_image(
    *,
    ctx_dir: Path,
    base_image: str,
    image_tag: str,
    no_cache: bool,
    install_repo: bool,
) -> subprocess.CompletedProcess:
    dockerfile = "\n".join(
        [
            f"FROM {base_image}",
            "",
            "WORKDIR /workspace",
            "COPY . /workspace",
            "",
            "ENV PYTHONUNBUFFERED=1",
            'ENV PATH="/root/.local/bin:${PATH}"',
            'ENV PYTHONPATH="/workspace:/workspace/src:${PYTHONPATH}"',
            "",
            # Make sure .venv exists and points at the shared venv.
            "RUN if [ -d /env/.venv ] && [ ! -e /workspace/.venv ]; then ln -s /env/.venv /workspace/.venv 2>/dev/null || true; fi",
        ]
        + (
            [
                "",
                # Optional: install the repo into the shared venv.
                # This may compile extensions for some repos, so keep it opt-in.
                "RUN if [ -x /workspace/.venv/bin/python ]; then \\",
                "      /workspace/.venv/bin/python -m pip install --no-cache-dir --no-build-isolation -e . || \\",
                "      /workspace/.venv/bin/python -m pip install --no-cache-dir --no-build-isolation . ; \\",
                "    fi",
            ]
            if install_repo
            else []
        )
        + [
            "",
            'CMD ["bash"]',
            "",
        ]
    )

    cmd = ["docker", "build", "-t", image_tag, "-f", "-", "."]
    if no_cache:
        cmd.insert(2, "--no-cache")
    return subprocess.run(
        cmd,
        cwd=str(ctx_dir),
        text=True,
        input=dockerfile,
        capture_output=True,
    )


def _build_final_image_from_repo_snapshot(
    *,
    repo_dir: Path,
    image_tag: str,
    no_cache: bool,
) -> subprocess.CompletedProcess:
    """
    Fallback: build directly from the per-commit Dockerfile under outputs/repos/<repo>/<repo>_<commit>/.
    This is slower than quarter-env reuse, but can succeed when quarter-env images cannot be built
    (e.g., native deps like wxPython, older PyYAML, etc.).
    """
    cmd = ["docker", "build", "-t", image_tag]
    if no_cache:
        cmd.insert(2, "--no-cache")
    cmd.append(repo_dir.as_posix())
    return subprocess.run(cmd, text=True, capture_output=True)


def _append_log(log_path: Path, record: dict) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(record) + "\n")


def _safe_format(template: str, values: dict[str, Any]) -> str:
    class _Default(dict):
        def __missing__(self, key: str) -> str:
            return ""

    try:
        return template.format_map(_Default(values))
    except Exception:
        return template


def _load_gt_patch(ds: dict) -> str:
    commit_json = ds.get("parsed_commit_content")
    if not isinstance(commit_json, str) or not commit_json.strip():
        return ""
    try:
        from swenext.commit_models.diff_classes import ParsedCommit

        commit = ParsedCommit(**json.loads(commit_json))
        return commit.get_patch(test_file=True, non_test_file=False)
    except Exception:
        return ""


def _as_message(role: str, content: str) -> dict[str, Any] | None:
    c = (content or "").strip()
    if not c:
        return None
    return {"role": role, "content": c}


def _extract_cmd_from_action(action: str) -> str:
    """
    Best-effort extraction of the shell command from an execute_bash action.
    """
    try:
        import re

        m = re.search(r"<parameter=cmd>(.*?)</parameter>", action or "", flags=re.DOTALL)
        return (m.group(1) or "").strip() if m else ""
    except Exception:
        return ""


def _parse_action_function_name(action: str) -> str:
    try:
        import re

        m = re.search(r"<function\s*=\s*([^>]+)>", action or "")
        return m.group(1).strip() if m else ""
    except Exception:
        return ""


def _as_tool_message(*, tool_name: str, content: str) -> dict[str, Any] | None:
    c = (content or "").strip()
    if not c:
        return None
    msg: dict[str, Any] = {"role": "tool", "content": c}
    if tool_name:
        msg["name"] = tool_name
    return msg


def _normalize_tool_content(*, tool_name: str, action: str, observation: str) -> str:
    """
    Heuristically trim very long tool outputs while preserving useful context.

    This keeps the first N characters and appends a short sentinel when
    truncation happens. Chatty commands like `find`, `ls`, and `pytest`
    are given a lower cap than typical file views, to reduce noise.
    """
    text = observation or ""
    if not text:
        return text

    # Default cap for generic tool outputs
    max_chars = 4000

    cmd = ""
    if tool_name == "execute_bash":
        cmd = _extract_cmd_from_action(action)
        lowered = cmd.lower()
        if lowered.startswith(("find ", "ls ", "ls -", "git status", "git diff", "pytest", "python -m pytest")):
            max_chars = 1500

    if len(text) <= max_chars:
        return text

    truncated = text[:max_chars]
    suffix = f"\n...[truncated tool output; original had {len(text)} characters]..."
    return truncated + suffix


def _convert_traj_obj_to_sft_messages(traj_obj: dict, *, include_system: bool) -> list[dict[str, Any]] | None:
    agent_args = traj_obj.get("agent_args") or {}
    ds = traj_obj.get("ds") or {}
    if not isinstance(agent_args, dict) or not isinstance(ds, dict):
        return None

    system_prompt = agent_args.get("system_prompt", "")
    instance_tmpl = agent_args.get("instance_prompt", "")
    problem_statement = traj_obj.get("problem_statement") or ds.get("problem_statement") or ""

    repo_path = ds.get("repo_path") or "/testbed"
    gt_patch = _load_gt_patch(ds)

    user_prompt = _safe_format(
        str(instance_tmpl or ""),
        {
            "problem_statement": problem_statement,
            "gt_patch": gt_patch,
            "working_dir": repo_path,
            "test_patch_hint": "",
            "candidate_patch": "",
            "candidate_patch_correctness": "incorrect",
        },
    )

    messages: list[dict[str, Any]] = []
    if include_system:
        m = _as_message("system", str(system_prompt or ""))
        if m:
            messages.append(m)
    m = _as_message("user", user_prompt)
    if m:
        messages.append(m)

    steps = traj_obj.get("trajectory_steps") or []
    if not isinstance(steps, list):
        steps = []

    for step in steps:
        if not isinstance(step, dict):
            continue
        thought = str(step.get("thought") or "").strip()
        action = str(step.get("action") or "").strip()
        tool_name = _parse_action_function_name(action)
        observation_raw = str(step.get("observation") or "").strip()
        observation = _normalize_tool_content(tool_name=tool_name, action=action, observation=observation_raw)

        assistant_content = ""
        if thought:
            assistant_content = thought
            if action:
                assistant_content += "\n\n" + action
        else:
            assistant_content = action

        am = _as_message("assistant", assistant_content)
        if am:
            messages.append(am)
        tm = _as_tool_message(tool_name=tool_name, content=observation)
        if tm:
            messages.append(tm)

    # HF "messages" format expects a top-level list of {role, content},
    # not wrapped in an outer {"messages": ...} object.
    return messages


def _iter_input_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if path.is_dir():
        return sorted([p for p in path.glob("*.jsonl") if p.is_file()])
    return sorted([Path(p) for p in path.parent.glob(path.name) if Path(p).is_file()])


def _convert_traj_jsonl_to_sft_messages(
    *, input_path: Path, output_path: Path, max_n: int = 0, include_system: bool = True
) -> tuple[int, int]:
    files = _iter_input_files(input_path)
    if not files:
        raise SystemExit(f"no input files found for: {input_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    skipped = 0
    with output_path.open("w", encoding="utf-8") as outf:
        for fp in files:
            for line in fp.read_text(encoding="utf-8").splitlines():
                if max_n and written >= max_n:
                    break
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    skipped += 1
                    continue
                if not isinstance(obj, dict):
                    skipped += 1
                    continue
                out = _convert_traj_obj_to_sft_messages(obj, include_system=include_system)
                if not out:
                    skipped += 1
                    continue
                outf.write(json.dumps(out, ensure_ascii=False) + "\n")
                written += 1
            if max_n and written >= max_n:
                break
    return written, skipped


def _main_convert_traj(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} convert-traj",
        description="Convert Trajectory JSONL into HF-style messages JSONL (each line is a JSON array of {role, content}).",
    )
    ap.add_argument("--input", required=True, help="Input trajectory JSONL file or directory.")
    ap.add_argument("--output", required=True, help="Output JSONL path (HF messages schema).")
    ap.add_argument("--max-n", type=int, default=0, help="Stop after N rows (0 = all).")
    ap.add_argument("--include-system", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    written, skipped = _convert_traj_jsonl_to_sft_messages(
        input_path=Path(args.input),
        output_path=Path(args.output),
        max_n=int(args.max_n),
        include_system=bool(args.include_system),
    )
    print(f"[sft] wrote {written} rows to {args.output} (skipped={skipped})")


def _build_and_push_final_images_for_commits(
    *,
    repo_name: str,
    commit_hashes: list[str],
    pushed_repo: str,
    do_push: bool,
    push_only_if_built: bool,
    build_missing_quarter_images: bool,
    no_cache: bool,
    install_repo: bool,
    log_path: Path,
    cleanup_after_push: bool = bool(int(os.environ.get("R2EGYM_DOCKER_CLEANUP_AFTER_PUSH", "1"))),
    keep_local_alias: bool = bool(int(os.environ.get("R2EGYM_DOCKER_KEEP_LOCAL_ALIAS", "0"))),
    prune_after_push: bool = bool(int(os.environ.get("R2EGYM_DOCKER_PRUNE_AFTER_PUSH", "1"))),
    prune_min_free_gb: int = int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_GB", "200")),
    prune_min_free_percent: int = int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_PERCENT", "5")),
    prune_max_pushes_between: int = int(os.environ.get("R2EGYM_DOCKER_PRUNE_MAX_PUSHES_BETWEEN", "50")),
) -> tuple[int, int, int]:
    ok = 0
    failed = 0
    skipped = 0

    # Best-effort: make repo root importable for scripts.* namespace imports.
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.docker_maintenance import maybe_prune_build_cache  # type: ignore

    dockerhub_ready = False

    def _ensure_dockerhub_ready() -> None:
        nonlocal dockerhub_ready
        if dockerhub_ready or not do_push:
            return
        _ensure_dockerhub_repo(pushed_repo, description=f"SWE-Next2 PR final images for {repo_name}")
        _docker_login_from_env()
        dockerhub_ready = True

    def _cleanup_local_tags(*, local_tag: str, remote_tag: str) -> None:
        if keep_local_alias:
            return
        # Delete both tags if present; layers will be GC'ed when unreferenced.
        for tag in [remote_tag, local_tag]:
            if not tag:
                continue
            subprocess.run(["docker", "rmi", "-f", tag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    for commit_hash in commit_hashes:
        if not isinstance(commit_hash, str) or not commit_hash:
            failed += 1
            continue

        repo_dir = _repo_dir_for_commit(repo_name, commit_hash)
        if repo_dir is None:
            print(f"[warn] missing repo dir for {repo_name} {commit_hash}, skipping")
            failed += 1
            continue

        dockerfile_path = repo_dir / "Dockerfile"
        if not dockerfile_path.is_file():
            print(f"[warn] missing Dockerfile under {repo_dir}, skipping")
            failed += 1
            continue

        profile = _extract_env_profile(dockerfile_path.read_text(encoding="utf-8"))
        if not profile:
            print(f"[warn] missing R2EGYM_ENV_PROFILE in {dockerfile_path}, skipping")
            failed += 1
            continue

        quarter_image = _ensure_quarter_env_image(
            repo_name,
            profile,
            build_missing=bool(build_missing_quarter_images),
            no_cache=bool(no_cache),
        )
        if not quarter_image:
            # Fallback: build directly from the per-commit Dockerfile.
            print(f"[warn] missing quarter-env image for {repo_name} {profile}; falling back to per-commit Dockerfile")
            with tempfile.TemporaryDirectory(prefix=f"ncb_repo_docker_{repo_name}_{commit_hash[:8]}_") as td:
                ctx_dir = Path(td)
                _copy_repo_snapshot_to_context(repo_dir, ctx_dir)
                _reconstruct_r2e_tests(repo_dir, ctx_dir)
                local_repo_component = repo_component_for_repo_key(repo_name)
                local_tag = f"local/{local_repo_component}_final:{commit_hash}"
                remote_tag = f"{pushed_repo}:{commit_hash}" if pushed_repo else ""
                build_tag = remote_tag if do_push else local_tag

                print(f"[build] {build_tag} (fallback=repo Dockerfile)")
                proc = _build_final_image_from_repo_snapshot(
                    repo_dir=ctx_dir,
                    image_tag=build_tag,
                    no_cache=bool(no_cache),
                )
                if proc.returncode != 0:
                    print(f"[error] docker build (fallback) failed for {build_tag}")
                    if proc.stdout:
                        print(proc.stdout)
                    if proc.stderr:
                        print(proc.stderr)
                    _append_log(
                        log_path,
                        {
                            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "repo_name": repo_name,
                            "commit_hash": commit_hash,
                            "quarter_env_image": None,
                            "image_tag": build_tag,
                            "status": "error",
                            "reason": "docker build failed (fallback repo Dockerfile)",
                        },
                    )
                    failed += 1
                    continue

                # Always keep a local alias matching the dataset convention when pushing.
                if do_push and build_tag != local_tag:
                    subprocess.run(["docker", "tag", build_tag, local_tag], capture_output=True, text=True)

                if do_push:
                    _ensure_dockerhub_ready()
                    print(f"[push] {build_tag}")
                    push_proc = subprocess.run(["docker", "push", build_tag], text=True, capture_output=True)
                    if push_proc.returncode != 0:
                        print(f"[error] docker push failed for {build_tag}")
                        if push_proc.stdout:
                            print(push_proc.stdout)
                        if push_proc.stderr:
                            print(push_proc.stderr)
                        _append_log(
                            log_path,
                            {
                                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "repo_name": repo_name,
                                "commit_hash": commit_hash,
                                "quarter_env_image": None,
                                "image_tag": build_tag,
                                "status": "error",
                                "reason": "docker push failed (fallback repo Dockerfile)",
                            },
                        )
                        failed += 1
                        continue

                _append_log(
                    log_path,
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "repo_name": repo_name,
                        "commit_hash": commit_hash,
                        "quarter_env_image": None,
                        "image_tag": build_tag,
                        "local_alias": local_tag,
                        "status": "success",
                        "pushed": bool(do_push),
                        "reason": "fallback repo Dockerfile",
                    },
                )
                ok += 1
                if do_push and cleanup_after_push:
                    _cleanup_local_tags(local_tag=local_tag, remote_tag=build_tag)
                    maybe_prune_build_cache(
                        record_push=True,
                        prune_after_push=bool(prune_after_push),
                        min_free_gb=int(prune_min_free_gb),
                        min_free_percent=int(prune_min_free_percent),
                        max_pushes_between_prunes=int(prune_max_pushes_between),
                        verbose=True,
                    )
            continue

        local_repo_component = repo_component_for_repo_key(repo_name)
        local_tag = f"local/{local_repo_component}_final:{commit_hash}"
        remote_tag = f"{pushed_repo}:{commit_hash}" if pushed_repo else ""
        build_tag = remote_tag if do_push else local_tag

        # Fast-path: if we already have the local alias, tag it to the remote
        # tag so we can push without rebuilding.
        if do_push and build_tag and build_tag != local_tag:
            if not _docker_image_exists(build_tag) and _docker_image_exists(local_tag):
                tag_proc = subprocess.run(
                    ["docker", "tag", local_tag, build_tag],
                    capture_output=True,
                    text=True,
                )
                if tag_proc.returncode != 0:
                    print(f"[warn] docker tag failed: {local_tag} -> {build_tag}")

        # If we're pushing, do NOT skip just because the tag exists locally:
        # the remote registry may still be missing the tag (e.g., previous push
        # interrupted), and `docker push` is idempotent ("Layer already exists").
        if _docker_image_exists(build_tag):
            if do_push:
                if push_only_if_built:
                    exists_remote, err = _remote_manifest_exists(build_tag)
                    if exists_remote:
                        print(f"[skip] {build_tag}: push_only_if_built enabled (tag exists on registry)")
                        _append_log(
                            log_path,
                            {
                                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "repo_name": repo_name,
                                "commit_hash": commit_hash,
                                "quarter_env_image": quarter_image,
                                "image_tag": build_tag,
                                "status": "skip",
                                "reason": "push_only_if_built (manifest exists on registry)",
                            },
                        )
                        skipped += 1
                        continue
                    print(f"[warn] push_only_if_built: remote manifest missing/unknown; pushing anyway: {build_tag}")
                    if err:
                        print(f"[warn] manifest inspect error: {err}")
                # Keep a local alias matching the dataset convention.
                if build_tag != local_tag and not _docker_image_exists(local_tag):
                    subprocess.run(
                        ["docker", "tag", build_tag, local_tag],
                        capture_output=True,
                        text=True,
                    )

                _ensure_dockerhub_ready()
                print(f"[push] {build_tag} (existing local image)")
                push_proc = subprocess.run(["docker", "push", build_tag], text=True, capture_output=True)
                if push_proc.returncode != 0:
                    print(f"[error] docker push failed for {build_tag}")
                    if push_proc.stdout:
                        print(push_proc.stdout)
                    if push_proc.stderr:
                        print(push_proc.stderr)
                    _append_log(
                        log_path,
                        {
                            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "repo_name": repo_name,
                            "commit_hash": commit_hash,
                            "quarter_env_image": quarter_image,
                            "image_tag": build_tag,
                            "status": "error",
                            "reason": "docker push failed (are you logged in?)",
                        },
                    )
                    failed += 1
                    continue

                _append_log(
                    log_path,
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "repo_name": repo_name,
                        "commit_hash": commit_hash,
                        "quarter_env_image": quarter_image,
                        "image_tag": build_tag,
                        "local_alias": local_tag,
                        "status": "success",
                        "pushed": True,
                        "reason": "pushed existing local image tag",
                    },
                )
                ok += 1
                if do_push and cleanup_after_push:
                    _cleanup_local_tags(local_tag=local_tag, remote_tag=build_tag)
                    maybe_prune_build_cache(
                        record_push=True,
                        prune_after_push=bool(prune_after_push),
                        min_free_gb=int(prune_min_free_gb),
                        min_free_percent=int(prune_min_free_percent),
                        max_pushes_between_prunes=int(prune_max_pushes_between),
                        verbose=True,
                    )
                continue

            print(f"[skip] image already exists: {build_tag}")
            _append_log(
                log_path,
                {
                    "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "repo_name": repo_name,
                    "commit_hash": commit_hash,
                    "quarter_env_image": quarter_image,
                    "image_tag": build_tag,
                    "status": "skip",
                    "reason": "image already exists locally",
                },
            )
            skipped += 1
            continue

        with tempfile.TemporaryDirectory(prefix=f"ncb_ctx_{repo_name}_{commit_hash[:8]}_") as td:
            ctx_dir = Path(td)
            _copy_repo_snapshot_to_context(repo_dir, ctx_dir)
            _reconstruct_r2e_tests(repo_dir, ctx_dir)

            print(f"[build] {build_tag} (base={quarter_image})")
            proc = _build_final_image(
                ctx_dir=ctx_dir,
                base_image=quarter_image,
                image_tag=build_tag,
                no_cache=bool(no_cache),
                install_repo=bool(install_repo),
            )

            if proc.returncode != 0:
                print(f"[error] docker build failed for {build_tag}")
                if proc.stdout:
                    print(proc.stdout)
                if proc.stderr:
                    print(proc.stderr)
                _append_log(
                    log_path,
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "repo_name": repo_name,
                        "commit_hash": commit_hash,
                        "quarter_env_image": quarter_image,
                        "image_tag": build_tag,
                        "status": "error",
                        "reason": "docker build failed",
                    },
                )
                failed += 1
                continue

        # Always keep a local alias matching the dataset convention when pushing.
        if do_push and build_tag != local_tag:
            subprocess.run(["docker", "tag", build_tag, local_tag], capture_output=True, text=True)

        if do_push:
            _ensure_dockerhub_ready()
            print(f"[push] {build_tag}")
            push_proc = subprocess.run(["docker", "push", build_tag], text=True, capture_output=True)
            if push_proc.returncode != 0:
                print(f"[error] docker push failed for {build_tag}")
                if push_proc.stdout:
                    print(push_proc.stdout)
                if push_proc.stderr:
                    print(push_proc.stderr)
                _append_log(
                    log_path,
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "repo_name": repo_name,
                        "commit_hash": commit_hash,
                        "quarter_env_image": quarter_image,
                        "image_tag": build_tag,
                        "status": "error",
                        "reason": "docker push failed (are you logged in?)",
                    },
                )
                failed += 1
                continue

        _append_log(
            log_path,
            {
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "repo_name": repo_name,
                "commit_hash": commit_hash,
                "quarter_env_image": quarter_image,
                "image_tag": build_tag,
                "local_alias": local_tag,
                "status": "success",
                "pushed": bool(do_push),
            },
        )
        ok += 1
        if do_push and cleanup_after_push:
            _cleanup_local_tags(local_tag=local_tag, remote_tag=build_tag)
            maybe_prune_build_cache(
                record_push=True,
                prune_after_push=bool(prune_after_push),
                min_free_gb=int(prune_min_free_gb),
                min_free_percent=int(prune_min_free_percent),
                max_pushes_between_prunes=int(prune_max_pushes_between),
                verbose=True,
            )

    return ok, skipped, failed


def _main_build_pr(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} build-pr",
        description="Build (and push) final images for PR commits with exec_type==NEW_COMMIT_BETTER using quarter-env images.",
    )
    ap.add_argument("--repo-name", required=True)
    ap.add_argument(
        "--exec-summary-path",
        default="",
        help="Path to outputs/exec_summaries/<repo>_exec_summary.jsonl (defaults based on repo-name).",
    )
    ap.add_argument("--max-k", type=int, default=0, help="Limit number of commits (0 = no limit).")
    ap.add_argument(
        "--commit-hash",
        action="append",
        default=[],
        help="Only build/push these commit hash(es). Repeatable. (default: all NEW_COMMIT_BETTER commits)",
    )
    ap.add_argument(
        "--dockerhub-repo",
        default="",
        help="Docker Hub repo to push to, e.g. lllqaq/apprise-final. If omitted, defaults to ${DOCKERHUB_NAMESPACE}/${repo_name}-final.",
    )
    ap.add_argument("--push", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument(
        "--build-missing-quarter-images",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="If quarter-env image is missing locally, build it from outputs/env_docker.",
    )
    ap.add_argument("--no-cache", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument(
        "--install-repo",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Install repo into the shared venv during image build (may compile extensions).",
    )
    ap.add_argument(
        "--log-path",
        default="outputs/logs/pr_new_commit_better_push_images.log",
        help="JSONL log path (default: outputs/logs/pr_new_commit_better_push_images.log).",
    )
    ap.add_argument("--cleanup-after-push", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument(
        "--keep-local-alias",
        action=argparse.BooleanOptionalAction,
        default=bool(int(os.environ.get("R2EGYM_DOCKER_KEEP_LOCAL_ALIAS", "0"))),
        help="Keep local/<repo>_final:<commit> tags even after successful push (default: false).",
    )
    ap.add_argument(
        "--prune-after-push",
        action=argparse.BooleanOptionalAction,
        default=bool(int(os.environ.get("R2EGYM_DOCKER_PRUNE_AFTER_PUSH", "1"))),
        help="Run docker builder prune periodically after pushes (default: true).",
    )
    ap.add_argument(
        "--prune-min-free-gb",
        type=int,
        default=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_GB", "200")),
    )
    ap.add_argument(
        "--prune-min-free-percent",
        type=int,
        default=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_PERCENT", "5")),
    )
    ap.add_argument(
        "--prune-max-pushes-between",
        type=int,
        default=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MAX_PUSHES_BETWEEN", "50")),
        help="Prune at least once every N successful pushes (0 disables this trigger).",
    )
    args = ap.parse_args(argv)

    repo_name = args.repo_name
    exec_summary_path = (
        Path(args.exec_summary_path)
        if args.exec_summary_path
        else Path("outputs") / "exec_summaries" / f"{repo_name}_exec_summary.jsonl"
    )
    if not exec_summary_path.is_file():
        raise SystemExit(f"exec summary not found: {exec_summary_path}")

    commits = _iter_new_commit_better_from_exec_summary(exec_summary_path)
    if args.commit_hash:
        wanted = [c.strip() for c in args.commit_hash if isinstance(c, str) and c.strip()]
        wanted_set = set(wanted)
        commits = [c for c in commits if c in wanted_set]
    if args.max_k and args.max_k > 0:
        commits = commits[: args.max_k]

    pushed_repo = args.dockerhub_repo.strip() or _default_dockerhub_repo(repo_name)
    do_push = bool(args.push)
    if do_push and not pushed_repo:
        raise SystemExit(
            "push enabled but dockerhub repo is empty; set DOCKERHUB_NAMESPACE or pass --dockerhub-repo, or use --no-push."
        )
    push_only_if_built = bool(int(os.environ.get("R2EGYM_PUSH_ONLY_IF_BUILT", "0")))
    if do_push and not push_only_if_built:
        _ensure_dockerhub_repo(pushed_repo, description=f"SWE-Next2 PR final images for {repo_name}")
        _docker_login_from_env()

    log_path = Path(args.log_path)
    ok, skipped, failed = _build_and_push_final_images_for_commits(
        repo_name=repo_name,
        commit_hashes=commits,
        pushed_repo=pushed_repo,
        do_push=do_push,
        push_only_if_built=push_only_if_built,
        build_missing_quarter_images=bool(args.build_missing_quarter_images),
        no_cache=bool(args.no_cache),
        install_repo=bool(args.install_repo),
        log_path=log_path,
        cleanup_after_push=bool(args.cleanup_after_push),
        keep_local_alias=bool(args.keep_local_alias),
        prune_after_push=bool(args.prune_after_push),
        prune_min_free_gb=int(args.prune_min_free_gb),
        prune_min_free_percent=int(args.prune_min_free_percent),
        prune_max_pushes_between=int(args.prune_max_pushes_between),
    )

    print(f"[info] done: success={ok} skipped={skipped} failed={failed} log={log_path}")
    if failed > 0:
        raise SystemExit(1)


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    _load_repo_dotenv(repo_root)
    if len(sys.argv) > 1 and sys.argv[1] == "convert-traj":
        _main_convert_traj(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "build-pr":
        _main_build_pr(sys.argv[2:])
        return

    ap = argparse.ArgumentParser(
        description="Build (and optionally push) per-commit final images using quarter-env as base."
    )
    ap.add_argument("--repo-name", required=True)
    ap.add_argument(
        "--dataset-path",
        default="outputs/new_commit_better_dataset.json",
        help="Path to outputs/new_commit_better_dataset.json (default: outputs/new_commit_better_dataset.json).",
    )
    ap.add_argument("--max-k", type=int, default=0, help="Limit number of entries (0 = no limit).")
    ap.add_argument(
        "--dockerhub-repo",
        default="",
        help="Docker Hub repo to push to, e.g. lllqaq/apprise-final. If omitted, defaults to ${DOCKERHUB_NAMESPACE}/${repo_name}-final.",
    )
    ap.add_argument("--push", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument(
        "--build-missing-quarter-images",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="If quarter-env image is missing locally, build it from outputs/env_docker.",
    )
    ap.add_argument("--no-cache", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument(
        "--install-repo",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Install repo into the shared venv during image build (may compile extensions).",
    )
    ap.add_argument(
        "--log-path",
        default="outputs/logs/new_commit_better_push_images.log",
        help="JSONL log path (default: outputs/logs/new_commit_better_push_images.log).",
    )
    ap.add_argument(
        "--write-sft-messages",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also write HF-style SFT messages JSONL from traj/new_commit_better_full_traj/<repo>.jsonl (default: true).",
    )
    ap.add_argument(
        "--traj-input",
        default="",
        help="Trajectory JSONL input (default: traj/new_commit_better_full_traj/<repo>.jsonl).",
    )
    ap.add_argument(
        "--sft-output",
        default="",
        help="SFT messages JSONL output (default: traj/new_commit_better_only_context/<repo>.jsonl).",
    )
    ap.add_argument("--sft-include-system", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args()

    dataset_path = Path(args.dataset_path)
    if not dataset_path.is_file():
        raise SystemExit(f"dataset not found: {dataset_path}")

    rows = _read_json(dataset_path)
    if not isinstance(rows, list):
        raise SystemExit(f"expected dataset JSON array, got: {type(rows)}")

    selected = [r for r in rows if isinstance(r, dict) and r.get("repo_name") == args.repo_name]
    if args.max_k and args.max_k > 0:
        selected = selected[: args.max_k]

    log_path = Path(args.log_path)
    pushed_repo = args.dockerhub_repo.strip() or _default_dockerhub_repo(args.repo_name)
    do_push = bool(args.push)
    if do_push and not pushed_repo:
        raise SystemExit(
            "push enabled but dockerhub repo is empty; set DOCKERHUB_NAMESPACE or pass --dockerhub-repo, or use --no-push."
        )
    if do_push:
        _ensure_dockerhub_repo(pushed_repo, description=f"SWE-Next2 final images for {args.repo_name}")
        _docker_login_from_env()

    commit_hashes = []
    for row in selected:
        commit_hash = row.get("commit_hash")
        if isinstance(commit_hash, str) and commit_hash:
            commit_hashes.append(commit_hash)

    ok, skipped, failed = _build_and_push_final_images_for_commits(
        repo_name=args.repo_name,
        commit_hashes=commit_hashes,
        pushed_repo=pushed_repo,
        do_push=do_push,
        build_missing_quarter_images=bool(args.build_missing_quarter_images),
        no_cache=bool(args.no_cache),
        install_repo=bool(args.install_repo),
        log_path=log_path,
        cleanup_after_push=bool(int(os.environ.get("R2EGYM_DOCKER_CLEANUP_AFTER_PUSH", "1"))),
        keep_local_alias=bool(int(os.environ.get("R2EGYM_DOCKER_KEEP_LOCAL_ALIAS", "0"))),
        prune_after_push=bool(int(os.environ.get("R2EGYM_DOCKER_PRUNE_AFTER_PUSH", "1"))),
        prune_min_free_gb=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_GB", "200")),
        prune_min_free_percent=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MIN_FREE_PERCENT", "5")),
        prune_max_pushes_between=int(os.environ.get("R2EGYM_DOCKER_PRUNE_MAX_PUSHES_BETWEEN", "50")),
    )

    print(f"[info] done: success={ok} skipped={skipped} failed={failed} log={log_path}")
    if failed > 0:
        raise SystemExit(1)

    if args.write_sft_messages:
        traj_root = Path(os.environ.get("PR_TRAJ_ROOT", "outputs/traj"))
        traj_in = (
            Path(args.traj_input)
            if args.traj_input
            else traj_root / "new_commit_better_full_traj" / f"{args.repo_name}.jsonl"
        )
        sft_out = (
            Path(args.sft_output)
            if args.sft_output
            else traj_root / "new_commit_better_only_context" / f"{args.repo_name}.jsonl"
        )
        if not traj_in.is_file():
            print(f"[sft] skip (missing traj): {traj_in}")
        else:
            written, skipped_rows = _convert_traj_jsonl_to_sft_messages(
                input_path=traj_in,
                output_path=sft_out,
                include_system=bool(args.sft_include_system),
            )
            print(f"[sft] wrote {written} rows to {sft_out} (skipped={skipped_rows})")


if __name__ == "__main__":
    main()
