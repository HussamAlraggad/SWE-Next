#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
import time
import fcntl
import re
from pathlib import Path
from typing import Any
from typing import Any
from typing import Optional
from typing import TypeVar


T = TypeVar("T")

_ALL_REPO_SENTINELS = {"ALL", "*"}


def _is_all_repo_name(repo_name: str) -> bool:
    return (repo_name or "").strip().upper() in _ALL_REPO_SENTINELS


def _stable_key(repo_name: str | None, commit_hash: str | None) -> str | None:
    if not isinstance(repo_name, str) or not repo_name:
        return None
    if not isinstance(commit_hash, str) or not commit_hash:
        return None
    return f"{repo_name}:{commit_hash}"


def _llm_slug(llm_name: str | None) -> str:
    """
    Convert an LLM identifier into a stable, filesystem-safe suffix.

    Examples:
      - "openai/gpt-5-mini" -> "gpt-5-mini"
      - "minimax-m2" -> "minimax-m2"
    """
    raw = (llm_name or "").strip()
    if not raw:
        return "unknown"
    raw = raw.removeprefix("openai/").removeprefix("OPENAI/")  # type: ignore[attr-defined]
    raw = raw.lower()
    # Keep common filename-safe chars; replace everything else with underscore.
    safe = []
    for c in raw:
        if c.isalnum() or c in "._-":
            safe.append(c)
        else:
            safe.append("_")
    out = "".join(safe).strip("._-") or "unknown"
    out = re.sub(r"_+", "_", out)
    return out


def _load_repo_dotenv(repo_root: Path) -> None:
    """
    Best-effort load of repo-local `.env` (supports lines like `export KEY=VALUE`).
    Does nothing if the file is missing or unreadable.
    """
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
        # Trim simple single/double quoting.
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        os.environ[key] = val


def _traj_is_success(traj_obj: dict[str, Any]) -> bool:
    v = traj_obj.get("reward")
    # reward may be 1/0, 1.0/0.0, or boolean in some modes.
    return v is True or v == 1 or v == 1.0


def _locked_write_line(fh, line: str) -> None:
    if not line.endswith("\n"):
        line += "\n"
    locked = False
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        locked = True
    except OSError:
        locked = False
    try:
        fh.write(line)
        fh.flush()
    finally:
        if locked:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _apply_shard(items: list[T], *, num_shards: int, shard_index: int) -> list[T]:
    if num_shards <= 1:
        return items
    return [x for i, x in enumerate(items) if (i % num_shards) == shard_index]


def _slice_worklist(items: list[T], *, start_k: int, max_k: int) -> list[T]:
    """
    Deterministically slice a worklist in file/order space.

    - start_k: skip the first N items
    - max_k: take at most K items after skipping (0 = no limit)
    """
    s = max(0, int(start_k))
    if s:
        items = items[s:]
    mk = int(max_k)
    if mk and mk > 0:
        items = items[:mk]
    return items


def _parse_bool_token(token: str) -> bool | None:
    t = (token or "").strip().lower()
    if t in {"1", "true", "yes", "y", "on"}:
        return True
    if t in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _normalize_bool_optional_flags(argv: list[str]) -> list[str]:
    """
    Accept common CLI patterns like `--use-fn-calling True/False` even though
    argparse's BooleanOptionalAction expects a bare flag.
    """
    out: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in {"--use-fn-calling", "--no-use-fn-calling"}:
            if (i + 1) < len(argv):
                b = _parse_bool_token(argv[i + 1])
                if b is not None:
                    if a == "--use-fn-calling":
                        out.append("--use-fn-calling" if b else "--no-use-fn-calling")
                    else:
                        out.append("--no-use-fn-calling" if b else "--use-fn-calling")
                    i += 2
                    continue
        out.append(a)
        i += 1
    return out


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _iter_new_commit_better(exec_summary_path: Path) -> list[str]:
    commits: list[str] = []
    with exec_summary_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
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
    # Preserve file order but de-duplicate
    seen: set[str] = set()
    out: list[str] = []
    for c in commits:
        if c in seen:
            continue
        seen.add(c)
        out.append(c)
    return out


def _repo_dir_for_commit(repo_name: str, commit_hash: str) -> Path | None:
    new_layout = Path("outputs") / "repos" / repo_name / f"{repo_name}_{commit_hash}"
    if new_layout.is_dir():
        return new_layout
    legacy = Path("outputs") / "repos" / f"{repo_name}_{commit_hash}"
    if legacy.is_dir():
        return legacy
    return None


def _docker_image_exists(image: str) -> bool:
    return (
        subprocess.run(
            ["docker", "image", "inspect", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _docker_manifest_exists(image: str) -> bool:
    # Works for Docker Hub and most registries when logged in (or for public images).
    return (
        subprocess.run(
            ["docker", "manifest", "inspect", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _infer_test_file_paths_from_test_patch(test_patch: object) -> list[str]:
    """
    Best-effort inference of original repo-relative test paths from a SWE-bench-style `test_patch`.

    Many older datasets did not serialize `test_file_paths` inside execution_result_content.
    For those rows, we can recover the file list from the unified diff headers in `test_patch`.
    """
    if not isinstance(test_patch, str) or not test_patch.strip():
        return []
    text = test_patch
    out: list[str] = []
    seen: set[str] = set()

    for m in re.finditer(r"^diff --git a/(.*?) b/(.*?)\s*$", text, flags=re.M):
        b = (m.group(2) or "").strip()
        if not b or b == "/dev/null":
            continue
        b = b.replace("\\\\", "/").lstrip("./")
        if b.startswith("/"):
            b = b[1:]
        if not b or ".." in b.split("/"):
            continue
        if b not in seen:
            seen.add(b)
            out.append(b)

    if out:
        return out

    # Fallback: parse +++ b/<path> lines.
    for m in re.finditer(r"^\+\+\+\s+b/(.*?)\s*$", text, flags=re.M):
        b = (m.group(1) or "").strip()
        if not b or b == "/dev/null":
            continue
        b = b.replace("\\\\", "/").lstrip("./")
        if b.startswith("/"):
            b = b[1:]
        if not b or ".." in b.split("/"):
            continue
        if b not in seen:
            seen.add(b)
            out.append(b)

    return out


def _try_pull_to_local(*, remote_tag: str, local_tag: str) -> bool:
    if not remote_tag:
        return False
    proc = subprocess.run(["docker", "pull", remote_tag], text=True, capture_output=True)
    if proc.returncode != 0:
        return False
    subprocess.run(["docker", "tag", remote_tag, local_tag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return _docker_image_exists(local_tag)


def _default_dockerhub_repo(repo_name: str) -> str:
    namespace = (
        os.environ.get("PR_DOCKERHUB_NAMESPACE")
        or os.environ.get("DOCKERHUB_NAMESPACE")
        or os.environ.get("DOCKERHUB_USERNAME")
        or ""
    ).strip()
    if not namespace:
        return ""
    suffix = os.environ.get("PR_DOCKERHUB_SUFFIX") or os.environ.get("DOCKERHUB_SUFFIX") or "-final"
    return f"{namespace}/{repo_name}{suffix}"


def _row_dockerhub_repo_for_all_mode(row_repo_name: str) -> str:
    """
    In --repo-name ALL mode, there is no single dockerhub repo. Derive the per-row
    repo using the same env-based convention as _default_dockerhub_repo.
    """
    return _default_dockerhub_repo((row_repo_name or "").strip().lower())


def _try_build_local_image(repo_dir: Path, docker_image: str) -> bool:
    parsed_commit_path = repo_dir / "parsed_commit.json"
    if not parsed_commit_path.is_file():
        return False
    old_commit = _read_json(parsed_commit_path).get("old_commit_hash")
    cmd = [
        "docker",
        "build",
        "--memory",
        "1000000000",
        "--progress=plain",
        "-t",
        docker_image,
        ".",
    ]
    if old_commit:
        cmd.extend(["--build-arg", f"OLD_COMMIT={old_commit}"])
    proc = subprocess.run(cmd, cwd=str(repo_dir), text=True, capture_output=True)
    if proc.returncode != 0:
        print(f"[warn] docker build failed for {docker_image}")
        print(proc.stdout)
        print(proc.stderr)
        return False
    return True


def _load_existing_images(traj_path: Path) -> set[str]:
    if not traj_path.is_file():
        return set()
    seen: set[str] = set()
    with traj_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ds = r.get("ds") or {}
            sk = _stable_key(ds.get("repo_name"), ds.get("commit_hash"))
            if sk:
                seen.add(sk)
            img = ds.get("docker_image")
            if isinstance(img, str) and img:
                seen.add(img)
            # Back-compat for older trajectories missing repo_name.
            ch = ds.get("commit_hash")
            if isinstance(ch, str) and ch:
                seen.add(ch)
    return seen


def _sft_index_path(sft_path: Path, repo_name: str) -> Path:
    return sft_path.parent / "_index" / f"{repo_name}.jsonl"


def _load_existing_from_sft_index(index_path: Path) -> set[str]:
    if not index_path.is_file():
        return set()
    seen: set[str] = set()
    with index_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if not isinstance(r, dict):
                continue
            sk = _stable_key(r.get("repo_name"), r.get("commit_hash"))
            if sk:
                seen.add(sk)
            img = r.get("docker_image")
            if isinstance(img, str) and img:
                seen.add(img)
            ch = r.get("commit_hash")
            if isinstance(ch, str) and ch:
                seen.add(ch)
    return seen


_ENV_PROFILE_RE = re.compile(r"R2EGYM_ENV_PROFILE(?:\s*=\s*|\s+)([^\s\\\"]+)")
_FROM_RE = re.compile(r"(?im)^\\s*FROM\\s+([^\\s]+)")


def _extract_env_profile(dockerfile_text: str) -> str | None:
    if not dockerfile_text:
        return None
    m = _ENV_PROFILE_RE.search(dockerfile_text)
    return m.group(1) if m else None


def _extract_python_base_image(dockerfile_text: str) -> str | None:
    if not dockerfile_text:
        return None
    m = _FROM_RE.search(dockerfile_text)
    if not m:
        return None
    return m.group(1).strip() or None


def _render_env_profile_dockerfile_from_pip_installs(
    *,
    profile: str,
    python_base_image: str,
    pip_installs: list[str],
    apt_packages: list[str] | None = None,
) -> str:
    apt = apt_packages or ["git", "build-essential", "curl"]
    apt_str = " ".join(apt)
    # Use JSON quoting so markers like "implementation_name=='cpython'" are safe.
    pkgs = " ".join(json.dumps(p) for p in pip_installs if isinstance(p, str) and p.strip())
    lines: list[str] = [
        "# syntax=docker/dockerfile:1",
        "",
        f"FROM {python_base_image}",
        "",
        f"ENV R2EGYM_ENV_PROFILE={profile}",
        "",
        "ENV DEBIAN_FRONTEND=noninteractive \\",
        "    PYTHONUNBUFFERED=1 \\",
        "    PIP_DISABLE_PIP_VERSION_CHECK=1",
        f"RUN apt-get update \\",
        f" && apt-get install -y --no-install-recommends {apt_str} \\",
        " && rm -rf /var/lib/apt/lists/*",
        "RUN python -m venv /env/.venv \\",
        " && /env/.venv/bin/python -m pip install --upgrade pip",
    ]
    if pkgs.strip():
        lines.append(f"RUN /env/.venv/bin/python -m pip install --no-cache-dir --ignore-installed {pkgs}")
    lines += [
        "",
        "WORKDIR /workspace",
        'CMD ["bash"]',
        "",
    ]
    return "\n".join(lines)


def _docker_image_exists(image: str) -> bool:
    return (
        subprocess.run(
            ["docker", "image", "inspect", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _ensure_quarter_env_image(
    *,
    image_tag: str,
    repo_name: str,
    profile: str,
    dockerfile_text: str,
) -> bool:
    # Avoid concurrent builds of the same image (e.g., when PR_TRAJ_NUM_SHARDS > 1).
    lock_dir = Path("outputs") / "env_docker" / "_locks"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in (image_tag or ""))
    lock_path = lock_dir / f"{safe}.lock"
    try:
        with lock_path.open("w") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            except OSError:
                pass

            if _docker_image_exists(image_tag):
                return True

            # If we have a dockerfile text, build from stdin using a tiny empty context.
            if dockerfile_text and dockerfile_text.strip():
                build_dir = Path("outputs") / "env_docker" / repo_name / profile
                build_dir.mkdir(parents=True, exist_ok=True)
                proc = subprocess.run(
                    ["docker", "build", "-t", image_tag, "-f", "-", build_dir.as_posix()],
                    input=dockerfile_text,
                    text=True,
                )
                return proc.returncode == 0
            # Fallback: try building from an existing outputs/env_docker dir.
            build_dir = Path("outputs") / "env_docker" / repo_name / profile
            if (build_dir / "Dockerfile").is_file():
                proc = subprocess.run(["docker", "build", "-t", image_tag, build_dir.as_posix()])
                return proc.returncode == 0
            return False
    except Exception:
        # If the lock file can't be opened for some reason, fall back to best-effort build.
        if _docker_image_exists(image_tag):
            return True
        if dockerfile_text and dockerfile_text.strip():
            build_dir = Path("outputs") / "env_docker" / repo_name / profile
            build_dir.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["docker", "build", "-t", image_tag, "-f", "-", build_dir.as_posix()],
                input=dockerfile_text,
                text=True,
            )
            return proc.returncode == 0
        build_dir = Path("outputs") / "env_docker" / repo_name / profile
        if (build_dir / "Dockerfile").is_file():
            proc = subprocess.run(["docker", "build", "-t", image_tag, build_dir.as_posix()])
            return proc.returncode == 0
        return False


def _ensure_quarter_env_dockerfile_for_dataset_row(
    *,
    ds: dict[str, Any],
    repo_name: str,
    profile: str,
) -> str:
    """
    Ensure outputs/env_docker/<repo>/<profile>/Dockerfile exists for this recipe row.

    Some recipe datasets may omit `quarter_env_dockerfile`. In that case, quarter-env
    image creation relies on a Dockerfile under outputs/env_docker. When that file is
    missing, trajectories fail early with `missing quarter-env image and build failed`.
    This helper reconstructs a minimal quarter-env Dockerfile from the same heuristics
    used by the extraction pipeline (base image selection + per-profile extra deps).
    """
    build_dir = Path("outputs") / "env_docker" / repo_name / profile
    dockerfile_path = build_dir / "Dockerfile"
    if dockerfile_path.is_file() and dockerfile_path.stat().st_size > 0:
        try:
            return dockerfile_path.read_text(encoding="utf-8")
        except Exception:
            return ""

    repo_dir_rel = ds.get("repo_dir_rel")
    if not isinstance(repo_dir_rel, str) or not repo_dir_rel:
        return ""
    repo_dir = Path(repo_dir_rel)
    if not repo_dir.is_dir():
        return ""

    parsed_commit_content = ds.get("parsed_commit_content")
    parsed_obj: dict[str, Any] | None = None
    if isinstance(parsed_commit_content, dict):
        parsed_obj = parsed_commit_content
    elif isinstance(parsed_commit_content, str) and parsed_commit_content.strip():
        try:
            parsed_obj = json.loads(parsed_commit_content)
        except Exception:
            parsed_obj = None
    if not isinstance(parsed_obj, dict):
        return ""

    try:
        from swenext.commit_models.diff_classes import ParsedCommit
        from swenext.repo_analysis.env_profile import load_env_profile_pip_installs
        from swenext.repo_analysis.repo_testextract import (
            _choose_python_base_image,
            _render_quarter_env_dockerfile,
        )

        commit = ParsedCommit.model_validate(parsed_obj)
    except Exception:
        return ""

    prev = os.environ.get("R2EGYM_ENV_PROFILE")
    try:
        os.environ["R2EGYM_ENV_PROFILE"] = profile
        extra_deps = load_env_profile_pip_installs(repo_name, profile=profile, include_extra=True)
    finally:
        if prev is None:
            os.environ.pop("R2EGYM_ENV_PROFILE", None)
        else:
            os.environ["R2EGYM_ENV_PROFILE"] = prev

    base_image = _choose_python_base_image(repo_name, profile, commit, repo_dir)
    dockerfile_text = _render_quarter_env_dockerfile(
        repo_name, profile, extra_deps, base_image=base_image
    )

    try:
        build_dir.mkdir(parents=True, exist_ok=True)
        dockerfile_path.write_text(dockerfile_text, encoding="utf-8")
    except Exception:
        return ""

    return dockerfile_text


def main() -> None:
    # When invoked as `python scripts/xxx.py`, Python sets sys.path[0] to the
    # scripts/ directory (not the repo root), so `import scripts.*` won't work
    # unless we add the repo root explicitly. This repo uses a `src/` layout,
    # so we also need to add `repo_root/src` to prefer the in-tree `r2egym`
    # package over any installed copy.
    repo_root = Path(__file__).resolve().parents[1]
    src_root = repo_root / "src"
    for p in (src_root, repo_root):
        sp = str(p)
        if sp not in sys.path:
            sys.path.insert(0, sp)
    _load_repo_dotenv(repo_root)

    ap = argparse.ArgumentParser(
        description="Generate trajectories for PR commits with exec_type==NEW_COMMIT_BETTER using locally built per-commit docker images."
    )
    ap.add_argument(
        "--repo-name",
        required=True,
        help=(
            "Repo key like 'pydantic_pydantic'. If --repo-dataset-path points to a multi-repo JSONL, "
            "you can pass ALL (or '*') to run every row in that file."
        ),
    )
    ap.add_argument(
        "--exec-summary-path",
        default="",
        help="Path to outputs/exec_summaries/<repo>_exec_summary.jsonl (defaults based on repo-name).",
    )
    ap.add_argument(
        "--traj-path",
        default="",
        help=(
            "Output JSONL path for trajectories. If unset, defaults to "
            "$PR_TRAJ_ROOT/pr_new_commit_better_full_traj/<repo>.jsonl (PR_TRAJ_ROOT defaults to outputs/traj)."
        ),
    )
    ap.add_argument(
        "--traj-write-path",
        default="",
        help=(
            "Optional write path for trajectories. When set, we still read --traj-path for "
            "skip-existing, but append new trajectories to --traj-write-path."
        ),
    )
    ap.add_argument("--max-k", type=int, default=0, help="Limit number of commits (0 = no limit).")
    ap.add_argument(
        "--start-k",
        type=int,
        default=int(os.environ.get("PR_TRAJ_START_K", "0")),
        help="Skip the first N tasks/commits before applying --max-k (default: 0).",
    )
    ap.add_argument("--skip-existing", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--rebuild-missing-images", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument("--llm-name", default=os.environ.get("PR_TRAJ_LLM_NAME", "gpt-5-mini"))
    ap.add_argument("--max-steps", type=int, default=int(os.environ.get("PR_TRAJ_MAX_STEPS", "40")))
    ap.add_argument("--max-steps-absolute", type=int, default=int(os.environ.get("PR_TRAJ_MAX_STEPS_ABS", "50")))
    ap.add_argument("--temperature", type=float, default=float(os.environ.get("PR_TRAJ_TEMPERATURE", "0")))
    ap.add_argument("--use-fn-calling", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--backend", default=os.environ.get("PR_TRAJ_BACKEND", "docker"))
    ap.add_argument("--scaffold", default=os.environ.get("PR_TRAJ_SCAFFOLD", "r2egym"))
    ap.add_argument("--max-reward-calc-time", type=int, default=int(os.environ.get("PR_TRAJ_REWARD_TIMEOUT", "300")))
    ap.add_argument(
        "--sft-path",
        default="",
        help=(
            "Append HF-style messages JSONL after each successful trajectory. If unset, defaults to "
            "$PR_TRAJ_ROOT/pr_new_commit_better_only_context/<repo>.jsonl (PR_TRAJ_ROOT defaults to outputs/traj)."
        ),
    )
    ap.add_argument(
        "--sft-write-path",
        default="",
        help=(
            "Optional write path for SFT messages. When set, we still read the index derived from "
            "--sft-path for skip-existing, but append new messages to --sft-write-path."
        ),
    )
    ap.add_argument(
        "--sft-index-write-path",
        default="",
        help=(
            "Optional write path for the SFT index JSONL. When set, we still read the index derived "
            "from --sft-path for skip-existing, but append new index entries to --sft-index-write-path."
        ),
    )
    ap.add_argument("--write-sft", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--sft-include-system", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument(
        "--dockerhub-repo",
        default=os.environ.get("PR_TRAJ_DOCKERHUB_REPO", ""),
        help=(
            "Docker Hub repo used for pulling per-commit images as <repo>:<commit>. "
            "Default: PR_TRAJ_DOCKERHUB_REPO, otherwise ${PR_DOCKERHUB_NAMESPACE}/${repo_name}${PR_DOCKERHUB_SUFFIX:-final} "
            "(falls back to DOCKERHUB_NAMESPACE/DOCKERHUB_USERNAME)."
        ),
    )
    ap.add_argument(
        "--num-shards",
        type=int,
        default=int(os.environ.get("PR_TRAJ_NUM_SHARDS", "1")),
        help="Split the worklist into N disjoint shards (default: 1).",
    )
    ap.add_argument(
        "--shard-index",
        type=int,
        default=int(os.environ.get("PR_TRAJ_SHARD_INDEX", "0")),
        help="Which shard to run (0-based, default: 0).",
    )
    ap.add_argument(
        "--dataset-path",
        default="",
        help=(
            "Optional recipe dataset JSONL. If provided, each line is a ds dict and we will run trajectories "
            "without requiring per-commit final images (uses docker_image_override + mounted repo snapshot)."
        ),
    )
    ap.add_argument(
        "--repo-dataset-path",
        default="",
        help=(
            "Optional SWE-bench style repo_datasets JSONL (e.g. outputs/repo_datasets/<repo>_pr.jsonl). "
            "When provided, we will use row['dockerfile'] to build missing images on-demand."
        ),
    )
    ap.add_argument(
        "--repo-dataset-root",
        default="outputs/repo_datasets",
        help="Root directory for resolving metadata_path in repo_datasets rows (default: outputs/repo_datasets).",
    )
    ap.add_argument(
        "--use-env-profile-image",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "When --repo-dataset-path is used, run trajectories from a shared env-profile image "
            "(built from row['env_profile_dockerfile']) and clone the repo at runtime, instead "
            "of building/pulling per-commit final images from row['dockerfile']."
        ),
    )
    ap.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Parse dataset/build images, but do not call runagent or write outputs.",
    )
    args = ap.parse_args(_normalize_bool_optional_flags(sys.argv[1:]))

    repo_name = args.repo_name
    is_all_repos = _is_all_repo_name(repo_name)
    num_shards = int(args.num_shards)
    shard_index = int(args.shard_index)
    start_k = int(args.start_k)
    if num_shards < 1:
        raise SystemExit("--num-shards must be >= 1")
    if shard_index < 0 or shard_index >= num_shards:
        raise SystemExit(f"--shard-index must be in [0, {num_shards - 1}]")

    exec_summary_path = (
        Path(args.exec_summary_path)
        if args.exec_summary_path
        else Path("outputs") / "exec_summaries" / f"{repo_name}_exec_summary.jsonl"
    )
    # Default traj root depends on the model name (so different LLMs write to
    # different folders), unless the caller overrides PR_TRAJ_ROOT explicitly.
    default_traj_root = Path("outputs") / f"traj_{_llm_slug(args.llm_name)}"
    traj_root = Path(os.environ.get("PR_TRAJ_ROOT", str(default_traj_root)))
    traj_read_path = (
        Path(args.traj_path)
        if args.traj_path
        else traj_root / "pr_new_commit_better_full_traj" / f"{repo_name}.jsonl"
    )
    traj_write_path = Path(args.traj_write_path) if args.traj_write_path else traj_read_path
    traj_write_path.parent.mkdir(parents=True, exist_ok=True)

    sft_path: Path | None = None
    sft_index_path: Path | None = None
    sft_write_path: Path | None = None
    sft_index_write_path: Path | None = None
    if args.write_sft:
        sft_path = (
            Path(args.sft_path)
            if args.sft_path
            else traj_root / "pr_new_commit_better_only_context" / f"{repo_name}.jsonl"
        )
        sft_path.parent.mkdir(parents=True, exist_ok=True)
        sft_index_path = _sft_index_path(sft_path, repo_name)
        sft_index_path.parent.mkdir(parents=True, exist_ok=True)
        sft_write_path = Path(args.sft_write_path) if args.sft_write_path else sft_path
        sft_write_path.parent.mkdir(parents=True, exist_ok=True)
        sft_index_write_path = (
            Path(args.sft_index_write_path) if args.sft_index_write_path else sft_index_path
        )
        sft_index_write_path.parent.mkdir(parents=True, exist_ok=True)

    raw_dockerhub_repo = (args.dockerhub_repo or "").strip()
    dockerhub_repo = raw_dockerhub_repo or _default_dockerhub_repo(repo_name)
    if dockerhub_repo:
        print(f"[info] dockerhub_repo={dockerhub_repo} (push disabled)")

    convert_to_sft: Any | None = None
    if sft_path is not None:
        try:
            from scripts.build_and_push_final_images_from_quarter_env import (  # type: ignore[reportMissingImports]
                _convert_traj_obj_to_sft_messages as convert_to_sft,
            )
        except Exception:
            convert_to_sft = None

    if not exec_summary_path.is_file():
        # If we have neither an inline dataset nor a repo-dataset file to derive
        # commits from, we require an exec summary.
        if not args.dataset_path and not args.repo_dataset_path:
            raise SystemExit(f"exec summary not found: {exec_summary_path}")

    dataset_rows: list[dict[str, Any]] = []
    commits: list[str] = []
    if args.dataset_path:
        ds_path = Path(args.dataset_path)
        if not ds_path.is_file():
            raise SystemExit(f"dataset not found: {ds_path}")
        with ds_path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    dataset_rows.append(obj)
        dataset_rows = _slice_worklist(dataset_rows, start_k=start_k, max_k=int(args.max_k))
        dataset_rows = _apply_shard(dataset_rows, num_shards=num_shards, shard_index=shard_index)
        commits = [
            r.get("commit_hash")
            for r in dataset_rows
            if isinstance(r.get("commit_hash"), str) and r.get("commit_hash")
        ]
    else:
        # Default path: derive commits from the exec summary, but allow running
        # purely from a repo-dataset JSONL when the exec summary isn't available.
        if exec_summary_path.is_file():
            commits = _iter_new_commit_better(exec_summary_path)
            commits = _slice_worklist(commits, start_k=start_k, max_k=int(args.max_k))
            commits = _apply_shard(commits, num_shards=num_shards, shard_index=shard_index)
        else:
            commits = []

    existing = _load_existing_images(traj_read_path) if args.skip_existing else set()
    if args.skip_existing and sft_index_path is not None:
        existing |= _load_existing_from_sft_index(sft_index_path)
    if existing:
        print(
            f"[info] {len(existing)} trajectories already exist in {traj_read_path}, will skip duplicates"
        )
    if num_shards > 1:
        print(f"[info] sharding enabled: shard={shard_index}/{num_shards} (0-based)")

    runagent: Any | None = None
    if not bool(args.dry_run):
        from swenext.agenthub.run.edit import runagent as _runagent

        runagent = _runagent

    exp_name = f"pr_new_commit_better_{repo_name}_{int(time.time())}"
    ok = 0
    skipped = 0
    failed = 0

    with traj_write_path.open("a", encoding="utf-8") as outf, (
        sft_write_path.open("a", encoding="utf-8")
        if sft_write_path is not None
        else open(os.devnull, "w", encoding="utf-8")
    ) as sftf:
        # gpt-5 models require temperature=1.0 (LiteLLM rejects temperature=0).
        if isinstance(args.llm_name, str) and args.llm_name.startswith("gpt-5") and float(args.temperature) == 0.0:
            args.temperature = 1.0

        if args.dataset_path:
            for ds in dataset_rows:
                commit = ds.get("commit_hash")
                if not isinstance(commit, str) or not commit:
                    failed += 1
                    continue
                if (_stable_key(ds.get("repo_name") or repo_name, commit) in existing) or (
                    ds.get("docker_image") in existing
                ):
                    skipped += 1
                    continue

                # Build mount config for this repo snapshot.
                repo_dir_rel = ds.get("repo_dir_rel")
                if not isinstance(repo_dir_rel, str) or not repo_dir_rel:
                    failed += 1
                    continue
                repo_dir = Path(repo_dir_rel)
                if not repo_dir.is_dir():
                    failed += 1
                    continue

                # Ensure quarter-env image exists (if needed).
                override = ds.get("docker_image_override")
                profile = ds.get("quarter_env_profile") or ""
                qdf = ds.get("quarter_env_dockerfile") or ""
                if (
                    isinstance(override, str)
                    and override
                    and isinstance(profile, str)
                    and profile
                    and isinstance(qdf, str)
                ):
                    if not qdf.strip():
                        qdf = _ensure_quarter_env_dockerfile_for_dataset_row(
                            ds=ds,
                            repo_name=str(ds.get("repo_name") or repo_name),
                            profile=profile,
                        )
                    if not _ensure_quarter_env_image(
                        image_tag=override,
                        repo_name=str(ds.get("repo_name") or repo_name),
                        profile=profile,
                        dockerfile_text=qdf,
                    ):
                        print(f"[warn] missing quarter-env image and build failed: {override}")
                        failed += 1
                        continue

                ds = dict(ds)
                ds.setdefault("repo_name", repo_name)
                ds.setdefault("repo_path", "/workspace")
                ds.setdefault("repo_src_path", "/mnt/repo")
                ds.setdefault("repo_copy_on_start", True)
                ds.setdefault("repo_copy_timeout", 1200)
                ds.setdefault("repo_install_on_start", True)
                ps = str(ds.get("problem_statement") or "").strip()
                if not ps or ps.upper() == "BLANK":
                    print(f"[warn] blank problem_statement for commit={commit}, skipping")
                    failed += 1
                    continue
                ds["docker_kwargs"] = {
                    "volumes": {
                        str(repo_dir.resolve()): {
                            "bind": "/mnt/repo",
                            "mode": "ro",
                        }
                    }
                }

                docker_id = ds.get("docker_image")
                print(f"[traj] {docker_id} (quarter-env)")
                try:
                    if bool(args.dry_run):
                        print(f"[dry-run] ready: repo={ds.get('repo_name')} commit={commit} image={docker_id}")
                        out = ""
                    else:
                        out = runagent(
                            ds=ds,
                            exp_name=exp_name,
                            max_steps=args.max_steps,
                            num_restarts=1,
                            max_steps_absolute=args.max_steps_absolute,
                            llm_name=args.llm_name,
                            temperature=args.temperature,
                            use_fn_calling=args.use_fn_calling,
                            backend=args.backend,
                            max_reward_calc_time=args.max_reward_calc_time,
                            max_iterations=1,
                            scaffold=args.scaffold,
                        )
                except Exception as exc:
                    print(f"[warn] trajectory failed for {docker_id}: {exc}")
                    failed += 1
                    continue

                if not bool(args.dry_run):
                    if not out:
                        failed += 1
                        continue
                    _locked_write_line(outf, out)
                existing.add(_stable_key(ds.get("repo_name") or repo_name, commit) or commit)
                docker_id = ds.get("docker_image")
                if isinstance(docker_id, str) and docker_id:
                    existing.add(docker_id)
                ok += 1

                traj_obj: dict[str, Any] | None = None
                if not bool(args.dry_run):
                    try:
                        o = json.loads(out)
                        if isinstance(o, dict):
                            traj_obj = o
                    except Exception:
                        traj_obj = None

                if (
                    (not bool(args.dry_run))
                    and sft_path is not None
                    and convert_to_sft is not None
                    and traj_obj is not None
                ):
                    try:
                        messages = convert_to_sft(traj_obj, include_system=bool(args.sft_include_system))
                        if messages:
                            _locked_write_line(sftf, json.dumps(messages, ensure_ascii=False))
                    except Exception:
                        pass

                if (not bool(args.dry_run)) and sft_index_write_path is not None:
                    try:
                        sft_index_write_path.parent.mkdir(parents=True, exist_ok=True)
                        with sft_index_write_path.open("a", encoding="utf-8") as idxf:
                            _locked_write_line(
                                idxf,
                                json.dumps(
                                    {
                                        "repo_name": ds.get("repo_name") or repo_name,
                                        "commit_hash": commit,
                                        "docker_image": docker_id,
                                        "ts": int(time.time()),
                                    }
                                ),
                            )
                    except Exception:
                        pass

            if bool(args.dry_run):
                print(
                    f"[info] dry-run processed {ok} rows (skipped={skipped}, failed={failed})"
                )
            else:
                print(
                    f"[info] wrote {ok} trajectories to {traj_write_path} "
                    f"(skipped={skipped}, failed={failed})"
                )
            return

        # Optional: map commit_hash -> SWE-bench repo_datasets row so we can
        # build/pull images from row['dockerfile'] rather than depending on outputs/repos.
        repo_dataset_by_commit: dict[str, dict[str, Any]] = {}
        repo_dataset_commits: list[str] = []
        repo_dataset_rows: list[dict[str, Any]] = []
        env_image_by_profile: dict[str, str] = {}
        repo_dataset_root = Path(args.repo_dataset_root)
        if args.repo_dataset_path:
            ds_path = Path(args.repo_dataset_path)
            if not ds_path.is_file():
                raise SystemExit(f"repo dataset not found: {ds_path}")
            with ds_path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(o, dict):
                        continue
                    # Support passing a monolithic multi-repo JSONL (e.g. outputs/all_new_commit_better_pr.jsonl)
                    # by filtering rows down to the target repo. Per-repo JSONLs already match this.
                    row_repo = o.get("repo_name") or o.get("repo_key") or o.get("repo")
                    if (
                        not is_all_repos
                        and isinstance(row_repo, str)
                        and row_repo
                        and row_repo != repo_name
                    ):
                        continue
                    repo_dataset_rows.append(o)
                    ch = o.get("commit_hash")
                    if isinstance(ch, str) and ch:
                        if not is_all_repos:
                            if ch not in repo_dataset_by_commit:
                                repo_dataset_commits.append(ch)
                            repo_dataset_by_commit[ch] = o

        # If we didn't get a commit list from exec summaries (e.g. the caller only
        # has a repo-dataset JSONL), derive the commit order directly from that file.
        if not is_all_repos and not commits and repo_dataset_commits:
            derived: list[str] = []
            for ch in repo_dataset_commits:
                row0 = repo_dataset_by_commit.get(ch) or {}
                exec_type = row0.get("exec_type")
                if isinstance(exec_type, str) and exec_type and exec_type != "NEW_COMMIT_BETTER":
                    continue
                derived.append(ch)
            commits = _slice_worklist(derived, start_k=start_k, max_k=int(args.max_k))
            commits = _apply_shard(commits, num_shards=num_shards, shard_index=shard_index)

        # Multi-repo portable mode: iterate each row directly to avoid commit-hash collisions.
        if is_all_repos and repo_dataset_rows:
            tasks: list[dict[str, Any]] = []
            for r in repo_dataset_rows:
                exec_type = r.get("exec_type")
                if isinstance(exec_type, str) and exec_type and exec_type != "NEW_COMMIT_BETTER":
                    continue
                tasks.append(r)
            tasks = _slice_worklist(tasks, start_k=start_k, max_k=int(args.max_k))
            tasks = _apply_shard(tasks, num_shards=num_shards, shard_index=shard_index)

            for row in tasks:
                row_repo = row.get("repo_name") or row.get("repo_key") or row.get("repo") or repo_name
                row_repo_name = str(row_repo)
                commit = row.get("commit_hash")
                if not isinstance(commit, str) or not commit:
                    failed += 1
                    continue

                docker_image = str(row.get("docker_image") or f"local/{row_repo_name}_final:{commit}")
                try:
                    name, *rest = docker_image.split(":", 1)
                    docker_image = name.lower() + ((":" + rest[0]) if rest else "")
                except Exception:
                    docker_image = docker_image.lower()

                sk = _stable_key(row_repo_name, commit)
                if (sk and sk in existing) or docker_image in existing:
                    skipped += 1
                    continue

                metadata_path = row.get("metadata_path")
                meta_obj: dict[str, Any] = {}
                if isinstance(metadata_path, str) and metadata_path:
                    mp = repo_dataset_root / metadata_path
                    if mp.is_file():
                        try:
                            meta_obj = json.loads(mp.read_text(encoding="utf-8"))
                        except Exception:
                            meta_obj = {}

                use_env_profile_image = bool(args.use_env_profile_image)
                if use_env_profile_image:
                    env_df = row.get("env_profile_dockerfile") or meta_obj.get("env_profile_dockerfile")
                    profile = (
                        (row.get("env_profile") if isinstance(row.get("env_profile"), str) else None)
                        or _extract_env_profile(env_df if isinstance(env_df, str) else "")
                        or _extract_env_profile(str(row.get("dockerfile") or ""))
                        or ""
                    )
                    if (not isinstance(env_df, str) or not env_df.strip()) and profile:
                        pip_installs = (
                            row.get("env_profile_pip_installs")
                            or row.get("pip_installs")
                            or meta_obj.get("env_profile_pip_installs")
                        )
                        if not isinstance(pip_installs, list):
                            pip_installs = []
                        python_base_image = row.get("env_profile_python_base_image") or row.get("python_base_image")
                        if not isinstance(python_base_image, str) or not python_base_image.strip():
                            python_base_image = (
                                _extract_python_base_image(str(row.get("dockerfile") or "")) or "python:3.11-slim"
                            )
                        apt_packages = row.get("env_profile_apt_packages")
                        if not isinstance(apt_packages, list):
                            apt_packages = None
                        if pip_installs:
                            env_df = _render_env_profile_dockerfile_from_pip_installs(
                                profile=profile,
                                python_base_image=python_base_image,
                                pip_installs=[str(x) for x in pip_installs if isinstance(x, str) and x.strip()],
                                apt_packages=[str(x) for x in apt_packages] if apt_packages else None,
                            )
                    if not isinstance(env_df, str) or not env_df.strip() or not profile:
                        print(f"[warn] missing env-profile dockerfile for {row_repo_name} {commit}, skipping")
                        failed += 1
                        continue
                    safe_profile = "".join(c if (c.isalnum() or c in "._-") else "_" for c in profile.lower())
                    env_image = env_image_by_profile.get(safe_profile)
                    if not env_image:
                        env_image = f"local/{row_repo_name.lower()}_env:{safe_profile}"
                        env_image_by_profile[safe_profile] = env_image
                    if not _ensure_quarter_env_image(
                        image_tag=env_image,
                        repo_name=row_repo_name,
                        profile=profile,
                        dockerfile_text=env_df,
                    ):
                        print(f"[warn] env-profile image build failed: {env_image}")
                        failed += 1
                        continue
                    docker_image_to_run = env_image
                else:
                    docker_image_to_run = docker_image
                    row_dockerhub_repo = _row_dockerhub_repo_for_all_mode(row_repo_name)
                    remote_tag = f"{row_dockerhub_repo}:{commit}" if row_dockerhub_repo else ""
                    if not _docker_image_exists(docker_image_to_run):
                        if row_dockerhub_repo and _docker_manifest_exists(remote_tag):
                            print(f"[info] pulling existing remote image: {remote_tag}")
                            if not _try_pull_to_local(remote_tag=remote_tag, local_tag=docker_image_to_run):
                                print(f"[warn] docker pull failed for {remote_tag}")
                        if not _docker_image_exists(docker_image_to_run):
                            dockerfile_text = row.get("dockerfile") or meta_obj.get("dockerfile")
                            if not isinstance(dockerfile_text, str) or not dockerfile_text.strip():
                                print(f"[warn] missing dockerfile in repo dataset row for {row_repo_name} {commit}, skipping")
                                failed += 1
                                continue
                            print(f"[build] {docker_image_to_run}")
                            import tempfile

                            with tempfile.TemporaryDirectory(prefix="r2egym_ds_build_") as td:
                                proc = subprocess.run(
                                    ["docker", "build", "--progress=plain", "-t", docker_image_to_run, "-f", "-", td],
                                    input=dockerfile_text,
                                    text=True,
                                )
                                if proc.returncode != 0 or not _docker_image_exists(docker_image_to_run):
                                    print(f"[warn] docker build failed for {docker_image_to_run}")
                                    failed += 1
                                    continue

                parsed_commit_content = row.get("parsed_commit_content") or meta_obj.get("parsed_commit_content") or ""
                exec_content = row.get("execution_result_content") or meta_obj.get("execution_result_content") or ""
                expected_output_json = row.get("expected_output_json") or meta_obj.get("expected_output_json") or ""
                test_file_names = []
                test_file_codes = []
                test_file_paths = []
                try:
                    if isinstance(exec_content, str) and exec_content:
                        exec_obj = json.loads(exec_content)
                        test_file_names = exec_obj.get("test_file_names") or []
                        test_file_codes = exec_obj.get("test_file_codes") or []
                        test_file_paths = exec_obj.get("test_file_paths") or []
                except Exception:
                    pass
                if not test_file_paths:
                    test_file_paths = _infer_test_file_paths_from_test_patch(row.get("test_patch") or "")
                if (
                    isinstance(test_file_names, list)
                    and isinstance(test_file_paths, list)
                    and test_file_names
                    and test_file_paths
                    and len(test_file_paths) != len(test_file_names)
                ):
                    # Keep lists aligned for downstream path-preserving copy.
                    test_file_paths = list(test_file_paths)[: len(test_file_names)]
                    if len(test_file_paths) < len(test_file_names):
                        test_file_paths.extend([""] * (len(test_file_names) - len(test_file_paths)))

                ds: dict[str, Any] = {
                    "repo_name": str(row.get("repo_name") or row_repo_name),
                    "commit_hash": commit,
                    "docker_image": docker_image_to_run,
                    "repo_path": "/workspace",
                    "parsed_commit_content": parsed_commit_content,
                    "expected_output_json": expected_output_json,
                    "problem_statement": row.get("problem_statement") or "",
                    "test_file_names": test_file_names,
                    "test_file_codes": test_file_codes,
                    "test_file_paths": test_file_paths,
                }
                if use_env_profile_image:
                    ds["repo"] = row.get("repo") or row.get("repo_key") or row.get("repo_name") or ""
                    ds["base_commit"] = row.get("base_commit") or row.get("environment_setup_commit") or ""
                    ds["repo_clone_on_start"] = True

                print(f"[traj] {docker_image_to_run}")
                try:
                    if bool(args.dry_run):
                        print(
                            f"[dry-run] ready: repo={ds.get('repo_name')} commit={commit} image={docker_image_to_run}"
                        )
                        out = ""
                    else:
                        out = runagent(
                            ds=ds,
                            exp_name=exp_name,
                            max_steps=args.max_steps,
                            num_restarts=1,
                            max_steps_absolute=args.max_steps_absolute,
                            llm_name=args.llm_name,
                            temperature=args.temperature,
                            use_fn_calling=args.use_fn_calling,
                            backend=args.backend,
                            max_reward_calc_time=args.max_reward_calc_time,
                            max_iterations=1,
                            scaffold=args.scaffold,
                        )
                except Exception as exc:
                    print(f"[warn] trajectory failed for {docker_image_to_run}: {exc}")
                    failed += 1
                    continue

                if not bool(args.dry_run):
                    if not out:
                        failed += 1
                        continue
                    _locked_write_line(outf, out)
                existing.add(_stable_key(ds.get("repo_name"), commit) or commit)
                existing.add(docker_image_to_run)
                ok += 1

                if (not bool(args.dry_run)) and sft_path is not None and convert_to_sft is not None:
                    try:
                        o2 = json.loads(out)
                        if isinstance(o2, dict):
                            messages = convert_to_sft(o2, include_system=bool(args.sft_include_system))
                            if messages:
                                _locked_write_line(sftf, json.dumps(messages, ensure_ascii=False))
                    except Exception:
                        pass

                if (not bool(args.dry_run)) and sft_index_write_path is not None:
                    try:
                        sft_index_write_path.parent.mkdir(parents=True, exist_ok=True)
                        with sft_index_write_path.open("a", encoding="utf-8") as idxf:
                            _locked_write_line(
                                idxf,
                                json.dumps(
                                    {
                                        "repo_name": ds.get("repo_name") or row_repo_name,
                                        "commit_hash": commit,
                                        "docker_image": docker_image_to_run,
                                        "ts": int(time.time()),
                                    }
                                ),
                            )
                    except Exception:
                        pass

                # In multi-repo portable mode, default to deleting per-commit images after use to save disk.
                if not use_env_profile_image:
                    subprocess.run(
                        ["docker", "rmi", "-f", docker_image_to_run],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )

            if bool(args.dry_run):
                print(
                    f"[info] dry-run processed {ok} rows (skipped={skipped}, failed={failed})"
                )
            else:
                print(
                    f"[info] wrote {ok} trajectories to {traj_write_path} "
                    f"(skipped={skipped}, failed={failed})"
                )
            return

        for commit in commits:
            docker_image = f"local/{repo_name}_final:{commit}"
            if _stable_key(repo_name, commit) in existing or docker_image in existing:
                skipped += 1
                continue

            # If a repo_datasets row is available, prefer using it (portable mode).
            row = repo_dataset_by_commit.get(commit) if repo_dataset_by_commit else None
            if row is not None:
                use_env_profile_image = bool(args.use_env_profile_image)

                metadata_path = row.get("metadata_path")
                meta_obj: dict[str, Any] = {}
                if isinstance(metadata_path, str) and metadata_path:
                    mp = repo_dataset_root / metadata_path
                    if mp.is_file():
                        try:
                            meta_obj = json.loads(mp.read_text(encoding="utf-8"))
                        except Exception:
                            meta_obj = {}

                if use_env_profile_image:
                    env_df = row.get("env_profile_dockerfile") or meta_obj.get("env_profile_dockerfile")
                    profile = (
                        (row.get("env_profile") if isinstance(row.get("env_profile"), str) else None)
                        or _extract_env_profile(env_df if isinstance(env_df, str) else "")
                        or _extract_env_profile(str(row.get("dockerfile") or ""))
                        or ""
                    )
                    if (not isinstance(env_df, str) or not env_df.strip()) and profile:
                        pip_installs = row.get("env_profile_pip_installs") or row.get("pip_installs") or meta_obj.get("env_profile_pip_installs")
                        if not isinstance(pip_installs, list):
                            pip_installs = []
                        python_base_image = row.get("env_profile_python_base_image") or row.get("python_base_image")
                        if not isinstance(python_base_image, str) or not python_base_image.strip():
                            python_base_image = _extract_python_base_image(str(row.get("dockerfile") or "")) or "python:3.11-slim"
                        apt_packages = row.get("env_profile_apt_packages")
                        if not isinstance(apt_packages, list):
                            apt_packages = None
                        if pip_installs:
                            env_df = _render_env_profile_dockerfile_from_pip_installs(
                                profile=profile,
                                python_base_image=python_base_image,
                                pip_installs=[str(x) for x in pip_installs if isinstance(x, str) and x.strip()],
                                apt_packages=[str(x) for x in apt_packages] if apt_packages else None,
                            )
                    if not isinstance(env_df, str) or not env_df.strip():
                        print(
                            f"[warn] --use-env-profile-image set but env_profile_dockerfile/pip_installs are missing for {repo_name} {commit}, skipping"
                        )
                        failed += 1
                        continue
                    if not profile:
                        print(
                            f"[warn] could not infer R2EGYM_ENV_PROFILE from env_profile_dockerfile for {repo_name} {commit}, skipping"
                        )
                        failed += 1
                        continue
                    safe_profile = "".join(
                        c if (c.isalnum() or c in "._-") else "_" for c in profile.lower()
                    )
                    env_image = env_image_by_profile.get(safe_profile)
                    if not env_image:
                        env_image = f"local/{repo_name.lower()}_env:{safe_profile}"
                        env_image_by_profile[safe_profile] = env_image
                    if not _ensure_quarter_env_image(
                        image_tag=env_image,
                        repo_name=str(row.get("repo_name") or repo_name),
                        profile=profile,
                        dockerfile_text=env_df,
                    ):
                        print(f"[warn] env-profile image build failed: {env_image}")
                        failed += 1
                        continue
                    docker_image = env_image
                else:
                    # Prefer the docker_image from the repo-dataset row, but ensure it
                    # is a Docker-valid, lowercase repository name.
                    raw_docker_image = str(row.get("docker_image") or docker_image)
                    docker_image = raw_docker_image
                    try:
                        name, *rest = docker_image.split(":", 1)
                        docker_image = name.lower() + ((":" + rest[0]) if rest else "")
                    except Exception:
                        docker_image = docker_image.lower()

                    # Ensure image exists: prefer pulling from Docker Hub if configured, otherwise build from dockerfile.
                    remote_tag = f"{dockerhub_repo}:{commit}" if dockerhub_repo else ""
                    if not _docker_image_exists(docker_image):
                        if dockerhub_repo and _docker_manifest_exists(remote_tag):
                            print(f"[info] pulling existing remote image: {remote_tag}")
                            if not _try_pull_to_local(remote_tag=remote_tag, local_tag=docker_image):
                                print(f"[warn] docker pull failed for {remote_tag}")
                        if not _docker_image_exists(docker_image):
                            dockerfile_text = row.get("dockerfile") or meta_obj.get("dockerfile")
                            if not isinstance(dockerfile_text, str) or not dockerfile_text.strip():
                                print(
                                    f"[warn] missing dockerfile in repo dataset row for {repo_name} {commit}, skipping"
                                )
                                failed += 1
                                continue
                            print(f"[build] {docker_image}")
                            import tempfile

                            with tempfile.TemporaryDirectory(prefix="r2egym_ds_build_") as td:
                                proc = subprocess.run(
                                    ["docker", "build", "--progress=plain", "-t", docker_image, "-f", "-", td],
                                    input=dockerfile_text,
                                    text=True,
                                )
                                if proc.returncode != 0 or not _docker_image_exists(docker_image):
                                    print(f"[warn] docker build failed for {docker_image}")
                                    failed += 1
                                    continue
                            # Intentionally never push images from this script.

                # Prefer inline metadata embedded in the repo-dataset row, but keep
                # backward compatibility with the older metadata_path indirection.
                parsed_commit_content = (
                    row.get("parsed_commit_content")
                    or meta_obj.get("parsed_commit_content")
                    or ""
                )
                exec_content = (
                    row.get("execution_result_content")
                    or meta_obj.get("execution_result_content")
                    or ""
                )
                expected_output_json = (
                    row.get("expected_output_json")
                    or meta_obj.get("expected_output_json")
                    or ""
                )
                test_file_names = []
                test_file_codes = []
                test_file_paths = []
                try:
                    if isinstance(exec_content, str) and exec_content:
                        exec_obj = json.loads(exec_content)
                        test_file_names = exec_obj.get("test_file_names") or []
                        test_file_codes = exec_obj.get("test_file_codes") or []
                        test_file_paths = exec_obj.get("test_file_paths") or []
                except Exception:
                    pass
                if not test_file_paths:
                    test_file_paths = _infer_test_file_paths_from_test_patch(row.get("test_patch") or "")
                if (
                    isinstance(test_file_names, list)
                    and isinstance(test_file_paths, list)
                    and test_file_names
                    and test_file_paths
                    and len(test_file_paths) != len(test_file_names)
                ):
                    test_file_paths = list(test_file_paths)[: len(test_file_names)]
                    if len(test_file_paths) < len(test_file_names):
                        test_file_paths.extend([""] * (len(test_file_names) - len(test_file_paths)))

                ds = {
                    "repo_name": str(row.get("repo_name") or repo_name),
                    "commit_hash": commit,
                    "docker_image": docker_image,
                    "repo_path": "/workspace",
                    "parsed_commit_content": parsed_commit_content,
                    "expected_output_json": expected_output_json,
                    "problem_statement": row.get("problem_statement") or "",
                    "test_file_names": test_file_names,
                    "test_file_codes": test_file_codes,
                    "test_file_paths": test_file_paths,
                }
                if use_env_profile_image:
                    ds["repo"] = row.get("repo") or row.get("repo_key") or row.get("repo_name") or ""
                    ds["base_commit"] = row.get("base_commit") or row.get("environment_setup_commit") or ""
                    ds["repo_clone_on_start"] = True
            else:
                repo_dir = _repo_dir_for_commit(repo_name, commit)
                if repo_dir is None:
                    print(f"[warn] missing repo dir for {repo_name} {commit}, skipping")
                    failed += 1
                    continue

                if not _docker_image_exists(docker_image):
                    if not args.rebuild_missing_images:
                        print(f"[warn] missing docker image {docker_image}, skipping (use --rebuild-missing-images to rebuild)")
                        failed += 1
                        continue
                    print(f"[info] rebuilding missing image {docker_image} from {repo_dir}")
                    if not _try_build_local_image(repo_dir, docker_image):
                        failed += 1
                        continue

                parsed_commit_path = repo_dir / "parsed_commit.json"
                expected_path = repo_dir / "expected_test_output.json"
                syn_issue_path = repo_dir / "syn_issue.json"
                exec_result_path = repo_dir / "execution_result.json"
                if (
                    not parsed_commit_path.is_file()
                    or not expected_path.is_file()
                    or not syn_issue_path.is_file()
                ):
                    print(f"[warn] missing metadata files under {repo_dir}, skipping")
                    failed += 1
                    continue

                parsed_commit_content = parsed_commit_path.read_text(encoding="utf-8")
                expected_output_json = expected_path.read_text(encoding="utf-8")
                syn_issue = _read_json(syn_issue_path).get("syn_issue", "")

                ds = {
                    "repo_name": repo_name,
                    "commit_hash": commit,
                    "docker_image": docker_image,
                    "parsed_commit_content": parsed_commit_content,
                    "expected_output_json": expected_output_json,
                    "problem_statement": syn_issue,
                }
                ds["repo_install_on_start"] = True

            print(f"[traj] {docker_image}")
            try:
                if bool(args.dry_run):
                    print(f"[dry-run] ready: repo={ds.get('repo_name')} commit={commit} image={docker_image}")
                    out = ""
                else:
                    out = runagent(
                        ds=ds,
                        exp_name=exp_name,
                        max_steps=args.max_steps,
                        num_restarts=1,
                        max_steps_absolute=args.max_steps_absolute,
                        llm_name=args.llm_name,
                        temperature=args.temperature,
                        use_fn_calling=args.use_fn_calling,
                        backend=args.backend,
                        max_reward_calc_time=args.max_reward_calc_time,
                        max_iterations=1,
                        scaffold=args.scaffold,
                    )
            except Exception as exc:
                print(f"[warn] trajectory failed for {docker_image}: {exc}")
                failed += 1
                continue

            if not bool(args.dry_run):
                if not out:
                    failed += 1
                    continue
                _locked_write_line(outf, out)
            existing.add(_stable_key(ds.get("repo_name"), commit) or commit)
            existing.add(docker_image)
            ok += 1

            traj_obj2: dict[str, Any] | None = None
            is_success2 = False
            if not bool(args.dry_run):
                try:
                    o2 = json.loads(out)
                    if isinstance(o2, dict):
                        traj_obj2 = o2
                        is_success2 = _traj_is_success(o2)
                except Exception:
                    traj_obj2 = None

            if (
                (not bool(args.dry_run))
                and sft_path is not None
                and convert_to_sft is not None
                and traj_obj2 is not None
            ):
                try:
                    messages = convert_to_sft(traj_obj2, include_system=bool(args.sft_include_system))
                    if messages:
                        _locked_write_line(sftf, json.dumps(messages, ensure_ascii=False))
                except Exception:
                    pass

            if (not bool(args.dry_run)) and sft_index_write_path is not None:
                try:
                    sft_index_write_path.parent.mkdir(parents=True, exist_ok=True)
                    with sft_index_write_path.open("a", encoding="utf-8") as idxf:
                        _locked_write_line(
                            idxf,
                            json.dumps(
                                {
                                    "repo_name": ds.get("repo_name") or repo_name,
                                    "commit_hash": commit,
                                    "docker_image": docker_image,
                                    "ts": int(time.time()),
                                }
                            ),
                        )
                except Exception:
                    pass

            # If we built/pulled a per-commit dataset image for this commit, delete it after use to save disk.
            # In --use-env-profile-image mode, docker_image points to a shared env image, so keep it.
            if row is not None and not bool(args.use_env_profile_image):
                subprocess.run(["docker", "rmi", "-f", docker_image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if dockerhub_repo:
                    subprocess.run(["docker", "rmi", "-f", f"{dockerhub_repo}:{commit}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    from scripts.docker_maintenance import maybe_prune_build_cache  # type: ignore

                    maybe_prune_build_cache(record_push=False)
                except Exception:
                    pass

    if bool(args.dry_run):
        print(f"[info] dry-run processed {ok} rows (skipped={skipped}, failed={failed})")
    else:
        print(f"[info] wrote {ok} trajectories to {traj_write_path} (skipped={skipped}, failed={failed})")


if __name__ == "__main__":
    main()
