import os, sys
import json
from time import sleep
import time
import uuid
import tempfile
import docker
from docker.models.containers import Container

from swenext.repo_analysis.execution_log_parser import parse_log_fn, decolor_dict_keys
from swenext.agenthub.runtime.base import (
    ExecutionEnvironment,
)
import base64
import subprocess
import datetime
import hashlib
import shutil
import uuid

import docker
import kubernetes
import tarfile
import io
import os
from swenext.agenthub.utils.log import get_logger
import re
import shlex
from pathlib import Path
from typing import Any
from swenext.agenthub.utils.utils import match_dockerimage_to_repo
from swenext.agenthub import SUPPORTED_REPOS, SKIP_FILES, SKIP_FILES_NEW, CMD_TIMEOUT
import concurrent.futures

from swenext.agenthub.trajectory.swebench_utils import (
    make_test_spec,
    swebench_parse,
)
from swenext.commit_models.diff_classes import ParsedCommit
from swenext.swesmith.utils import get_test_command

from kubernetes import client, config, watch

# For Kubernetes exec.
from kubernetes.stream import stream

DEFAULT_NAMESPACE = "default"
DOCKER_PATH = "/root/.venv/bin:/root/.local/bin:/root/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

from swebench.harness.constants import (
    APPLY_PATCH_FAIL,
    END_TEST_OUTPUT,
    FAIL_TO_FAIL,
    FAIL_TO_PASS,
    KEY_INSTANCE_ID,
    KEY_PREDICTION,
    MAP_REPO_VERSION_TO_SPECS,
    PASS_TO_FAIL,
    PASS_TO_PASS,
    RESET_FAILED,
    START_TEST_OUTPUT,
    TESTS_ERROR,
    TESTS_TIMEOUT,
    EvalType,
    ResolvedStatus,
    TestStatus,
)
from swebench.harness.test_spec.test_spec import TestSpec
from swebench.harness.log_parsers import MAP_REPO_TO_PARSER, get_eval_type
from swebench.harness.grading import get_eval_tests_report, get_resolution_status


##############################################################################
# Docker runtime
##############################################################################
class DockerRuntime(ExecutionEnvironment):
    """
    docker runtime is responsible for the interacting with the docker environment.
    In particular, it should allow for accomodating the features of the particualr docker envs used for r2e-edits
    - collect files
    - list files excluding test files etc
    """

    def __init__(
        self,
        ds,  # dataset entry: defaulting to this (required for all dockers moving forward)
        repo_path: str = "/testbed",  # main repo path (may be auto-detected after container start)
        alt_path: str = "/root",  # used for keeping useful scripts to be hidden from the agent
        docker_image: str = None,  # docker image to use (if not provided, will be inferred from ds)
        command: str = "/bin/bash",
        logger=None,
        backend="docker",
        **docker_kwargs,
    ):
        # check if ds is provided (required for all dockers moving forward)
        assert ds, f"Dataset not provided for docker image: {docker_image}"
        assert backend in ["docker", "kubernetes"], f"Invalid backend: {backend}"
        # swebench specific setup
        self.ds = ds
        self.backend = backend
        ds_image = None
        if "docker_image" in self.ds:
            ds_image = self.ds["docker_image"]
        elif "image_name" in self.ds:
            ds_image = self.ds["image_name"]
        else:
            raise ValueError(f"No docker image found in ds: {self.ds}")
        self.docker_image = ds_image if not docker_image else docker_image
        self.swebench_verified = "swebench" in self.docker_image
        self.swesmith = "swesmith" in self.docker_image
        if self.swesmith:
            image_name = self.ds['image_name'].replace('__', '_1776_')
            self.swebench_verified = False
            self.docker_image = f'jyangballin/{image_name}:latest'

        # Historical/legacy naming: some trajectories reference images as
        # `local/<repo>_final:<sha>`, while our Docker Hub namespace uses
        # `<ns>/<repo>-final:<sha>`.
        #
        # Keep this as a best-effort rewrite so reruns don't require access to
        # a separate `local/*` registry namespace.
        original_docker_image = self.docker_image
        self.docker_image = self._rewrite_local_final_to_mirror(self.docker_image)

        if self.swebench_verified:
            # also create a test spec for swebench verified dockers (useful for grading)
            self.test_spec = make_test_spec(self.ds)

        # set runtime params
        self.repo_path = repo_path
        self.alt_path = alt_path
        self.command = command
        self.repo_name = (
            self.ds["repo"] if self.swebench_verified or self.swesmith else self.ds["repo_name"]
        )
        if not self.swesmith:
            self.commit_json = (
                self.ds["parsed_commit"]
                if self.swebench_verified
                else self.ds["parsed_commit_content"]
            )
            self.commit = ParsedCommit(**json.loads(self.commit_json))
        self.docker_kwargs = docker_kwargs
        if logger is None:
            if self.backend == "docker":
                logger_name = "DockerRuntime"
            elif self.backend == "kubernetes":
                logger_name = "KubernetesRuntime"
            else:
                raise ValueError(f"Invalid backend: {self.backend}")
            self.logger = get_logger(logger_name)  # Pass the module name for clarity
        else:
            self.logger = logger

        if original_docker_image != self.docker_image:
            try:
                self.logger.info(
                    "Rewriting docker_image for pull/run: %s -> %s",
                    original_docker_image,
                    self.docker_image,
                )
            except Exception:
                pass

        if self.backend == "docker":
            self.client = docker.from_env(timeout=120)
        elif self.backend == "kubernetes":
            # Try in-cluster config first, fallback to kubeconfig
            try:
                config.load_incluster_config()
            except Exception:
                config.load_kube_config()
            self.client = client.CoreV1Api()

        # Start the container
        self.container = None
        self.container_name = self._get_container_name(self.docker_image)
        if self.backend == "kubernetes":
            # Generate a random UUID and truncate to 30 characters
            self.container_name = str(uuid.uuid4())
        self.start_container(
            self.docker_image, command, self.container_name, **docker_kwargs
        )

        # Auto-detect repo_path for per-commit images where the repo is copied
        # into /workspace (profile-based Dockerfile) instead of /testbed
        # (legacy/base Dockerfiles), unless explicitly provided by the caller
        # or dataset row.
        try:
            ds_repo_path = None
            if isinstance(self.ds, dict):
                ds_repo_path = self.ds.get("repo_path")
            if ds_repo_path:
                self.repo_path = str(ds_repo_path)
            detected = self._detect_repo_path()
            if detected:
                self.repo_path = detected
        except Exception:
            pass

        # Initialize the environment
        self.setup_env()
        if self.backend == "kubernetes":
            self.logger.info("Kubernetes environment initialized")
        else:
            self.logger.info("Docker environment initialized")
        self.logger.info("repo name: %s", self.repo_name)
        self.logger.info("Docker image: %s", self.docker_image)
        if self.backend == "docker":
            self.logger.info("Container ID: %s", self.container.id)
        elif self.backend == "kubernetes":
            # Assuming self.container is a V1Pod object after creation/retrieval
            pod_name = (
                self.container.metadata.name
                if self.container and self.container.metadata
                else "N/A"
            )
            self.logger.info("Pod Name: %s", pod_name)

    @staticmethod
    def _get_container_name(image_name: str) -> str:
        """Return name of container"""
        process_id = str(os.getpid())
        current_time = str(datetime.datetime.now())
        unique_string = current_time + process_id
        hash_object = hashlib.sha256(unique_string.encode())
        image_name_sanitized = image_name.replace("/", "-")
        image_name_sanitized = image_name_sanitized.replace(":", "-")
        return f"{image_name_sanitized}-{hash_object.hexdigest()[:10]}"

    @staticmethod
    def _rewrite_local_final_to_mirror(image: str) -> str:
        """
        Map `local/<repo>_final:<tag>` -> `<ns>/<repo>-final:<tag>`.

        This is a best-effort compatibility shim for trajectories that were
        recorded with legacy image naming conventions.
        """
        s = (image or "").strip()
        if not s.startswith("local/"):
            return s
        if ":" not in s:
            return s
        repo_part, tag = s.rsplit(":", 1)
        if not repo_part.endswith("_final"):
            return s
        repo_key = repo_part[len("local/") : -len("_final")]
        if not repo_key:
            return s
        ns = (os.environ.get("R2EGYM_LOCAL_IMAGE_MIRROR_NAMESPACE") or "lllqaq").strip() or "lllqaq"
        return f"{ns}/{repo_key}-final:{tag}"

    def _detect_repo_path(self) -> str | None:
        """
        Best-effort detection of where the repo lives inside the container.

        Profile-based commit images use /workspace, while older templates use /testbed.
        """
        if self.backend != "docker" or not self.container:
            return None
        try:
            # Prefer paths that *look like* the repo root, not merely those that exist.
            # Some images ship an empty `/testbed` directory while the real repo lives
            # under the image WORKDIR (often `/workspace`).
            container_workdir = None
            try:
                self.container.reload()
                container_workdir = (
                    ((self.container.attrs or {}).get("Config", {}) or {}).get("WorkingDir")
                    or None
                )
            except Exception:
                container_workdir = None

            candidates: list[str] = []
            try:
                ds_repo_path = self.ds.get("repo_path") if isinstance(self.ds, dict) else None
            except Exception:
                ds_repo_path = None
            for p in (ds_repo_path, self.repo_path, container_workdir, "/testbed", "/workspace"):
                if isinstance(p, str) and p.strip():
                    candidates.append(p.strip())

            seen: set[str] = set()
            uniq: list[str] = []
            for p in candidates:
                if p in seen:
                    continue
                seen.add(p)
                uniq.append(p)

            quoted = " ".join(shlex.quote(p) for p in uniq if p)
            if not quoted:
                return None

            probe = "\n".join(
                [
                    "set -eu",
                    # 1) Prefer paths with common repo markers.
                    f"for p in {quoted}; do",
                    "  if [ -d \"$p\" ]; then",
                    "    if [ -d \"$p/.git\" ] || [ -f \"$p/pyproject.toml\" ] || [ -f \"$p/setup.py\" ] || [ -f \"$p/setup.cfg\" ] || [ -f \"$p/requirements.txt\" ] || [ -f \"$p/Pipfile\" ] || [ -f \"$p/tox.ini\" ] || [ -f \"$p/pytest.ini\" ]; then",
                    "      echo \"$p\"; exit 0;",
                    "    fi",
                    "  fi",
                    "done",
                    # 2) Fall back to non-empty directories (ignoring .git).
                    f"for p in {quoted}; do",
                    "  if [ -d \"$p\" ]; then",
                    "    if command -v find >/dev/null 2>&1; then",
                    "      if [ -n \"$(find \"$p\" -mindepth 1 -maxdepth 1 ! -name .git -print -quit 2>/dev/null)\" ]; then",
                    "        echo \"$p\"; exit 0;",
                    "      fi",
                    "    else",
                    "      if [ -n \"$(ls -A \"$p\" 2>/dev/null || true)\" ]; then",
                    "        echo \"$p\"; exit 0;",
                    "      fi",
                    "    fi",
                    "  fi",
                    "done",
                    # 3) Final fallback: any existing directory in candidate order.
                    f"for p in {quoted}; do",
                    "  if [ -d \"$p\" ]; then echo \"$p\"; exit 0; fi",
                    "done",
                    "exit 0",
                ]
            )

            res = self.container.exec_run(
                cmd=["/bin/sh", "-c", probe],
                workdir="/",
                stdout=True,
                stderr=True,
                environment={"PATH": DOCKER_PATH},
            )
            out = (res.output or b"").decode("utf-8", errors="replace").strip().splitlines()
            if out:
                picked = (out[0] or "").strip()
                if picked:
                    return picked
        except Exception:
            return None
        return None

    def _ensure_repo_path_aliases(self) -> None:
        """
        Best-effort: make `/testbed` and `/workspace` stable aliases for the repo root.

        Goals:
        - Avoid path mismatches when agents/tools hardcode one of the two roots.
        - Avoid common self-referential symlink loops like `/workspace/workspace -> /workspace`.

        Safety:
        - Never delete mountpoints.
        - Only replace `/workspace` when it's missing or empty.
        """
        if self.backend != "docker":
            return
        try:
            repo_root = str(self.repo_path or "").strip()
            if not repo_root:
                return
            script = "\n".join(
                [
                    "set -eu",
                    f"REPO_ROOT={shlex.quote(repo_root)}",
                    "",
                    "# Remove known symlink loops that cause pytest to recurse.",
                    "if [ -L /workspace/workspace ]; then rm -f /workspace/workspace; fi",
                    "if [ -L \"$REPO_ROOT/workspace\" ]; then rm -f \"$REPO_ROOT/workspace\"; fi",
                    "",
                    "# Ensure /testbed points to repo root (unless repo root already is /testbed).",
                    "if [ \"$REPO_ROOT\" != '/testbed' ]; then",
                    "  if [ -e /testbed ] && [ ! -L /testbed ]; then",
                    "    if [ -d /testbed ] && command -v mountpoint >/dev/null 2>&1 && mountpoint -q /testbed; then",
                    "      :",
                    "    else",
                    "      rm -rf /testbed",
                    "    fi",
                    "  fi",
                    "  ln -sfn \"$REPO_ROOT\" /testbed",
                    "fi",
                    "",
                    "# If the repo actually lives at /workspace, don't rewrite /workspace itself.",
                    "if [ \"$REPO_ROOT\" = '/workspace' ]; then",
                    "  exit 0",
                    "fi",
                    "",
                    "# Ensure /workspace points to /testbed when safe (only replace if missing/empty).",
                    "if [ -L /workspace ]; then",
                    "  ln -snf /testbed /workspace",
                    "  exit 0",
                    "fi",
                    "",
                    "# Do not destroy mountpoints or non-empty directories.",
                    "if [ -d /workspace ]; then",
                    "  if command -v mountpoint >/dev/null 2>&1 && mountpoint -q /workspace; then",
                    "    exit 0",
                    "  fi",
                    "  if command -v find >/dev/null 2>&1; then",
                    "    if [ -n \"$(find /workspace -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)\" ]; then",
                    "      exit 0",
                    "    fi",
                    "  else",
                    "    if [ -n \"$(ls -A /workspace 2>/dev/null || true)\" ]; then",
                    "      exit 0",
                    "    fi",
                    "  fi",
                    "  rmdir /workspace 2>/dev/null || exit 0",
                    "  ln -s /testbed /workspace",
                    "  exit 0",
                    "fi",
                    "",
                    "if [ -e /workspace ]; then",
                    "  exit 0",
                    "fi",
                    "ln -s /testbed /workspace",
                ]
            )
            self.run("bash -lc " + shlex.quote(script), timeout=10, workdir="/")
        except Exception as e:
            self.logger.error(f"Failed to ensure repo path aliases (ignored): {repr(e)}")

    def _ensure_git_baseline(self, repo_path: str) -> None:
        """
        Ensure `repo_path` is a git working tree with an initial baseline commit.

        Many Docker images used by this project intentionally omit `.git` to keep
        image size small. However, trajectory logging relies on `git diff` to
        compute `output_patch`. Without a git repo, patch extraction becomes:
        `fatal: not a git repository ...`.

        This is best-effort and should never fail the whole run.
        """
        if not repo_path:
            return
        try:
	            self.run(
	                "bash -lc "
	                + shlex.quote(
                    "set -e\n"
                    f"if [ ! -d {shlex.quote(repo_path)} ]; then exit 0; fi\n"
                    f"cd {shlex.quote(repo_path)}\n"
                    "\n"
                    "# Git safety for newer versions.\n"
                    f"git config --global --add safe.directory {shlex.quote(repo_path)} >/dev/null 2>&1 || true\n"
                    "\n"
                    "is_git=0\n"
                    "if [ -d .git ] && [ -f .git/HEAD ]; then is_git=1; fi\n"
                    "if [ \"$is_git\" = '0' ]; then\n"
                    "  git init >/dev/null 2>&1\n"
                    "  git config user.email 'r2egym@local' >/dev/null 2>&1 || true\n"
                    "  git config user.name 'r2egym' >/dev/null 2>&1 || true\n"
                    "fi\n"
                    "\n"
                    "# Ensure harness artifacts are not tracked in diffs.\n"
                    "mkdir -p .git/info\n"
                    "cat >> .git/info/exclude <<'EOF'\n"
                    "# ---- r2egym harness / execution artifacts ----\n"
                    ".venv\n"
                    "r2e_tests\n"
                    "workspace\n"
                    "run_tests.sh\n"
                    "\n"
                    "# ---- common build/test caches (avoid polluting output_patch) ----\n"
                    "__pycache__/\n"
                    "*.pyc\n"
                    "*.pyo\n"
                    "*.pyd\n"
                    ".pytest_cache/\n"
                    ".mypy_cache/\n"
                    ".ruff_cache/\n"
                    ".hypothesis/\n"
                    ".coverage\n"
                    "coverage.xml\n"
                    "htmlcov/\n"
                    ".nox/\n"
                    ".tox/\n"
                    ".eggs/\n"
                    "*.egg-info/\n"
                    "*.dist-info/\n"
                    "build/\n"
                    "dist/\n"
                    "\n"
                    "# ---- agent scratch files (should never be part of a fix) ----\n"
                    "reproduce_issue.py\n"
                    "reproduce_issue*.py\n"
                    "edge_case_tests.py\n"
                    "edge_case_tests*.py\n"
                    "\n"
                    "# ---- editor/OS ----\n"
                    ".DS_Store\n"
                    "*.swp\n"
                    "*.swo\n"
                    "EOF\n"
                    "\n"
                    "# Create a baseline commit only for freshly-initialized repos.\n"
                    "if [ \"$is_git\" = '0' ]; then\n"
                    "  git add -A\n"
                    "  git commit --allow-empty -m 'baseline' >/dev/null 2>&1 || true\n"
                    "fi\n"
                ),
                timeout=180,
                workdir="/",
            )
        except Exception as e:
            self.logger.error(f"Failed to ensure git baseline (ignored): {repr(e)}")

    def _ensure_python_shims(self) -> None:
        """
        Best-effort: install tiny python shims under `/tmp/r2egym_shims`.

        These shims help avoid common environment/pipeline failures without
        modifying the repo under test:

        - `sitecustomize.py`: pins stdlib `json` even if the repo provides a
          top-level `json/` resource directory (PEP 420 namespace shadowing).
        - `symbol.py`: shim for Python 3.11+ where stdlib `symbol` was removed.
        - `r2egym_pytest_shims.py`: minimal pytest plugin to provide common
          options expected by some repos' conftest (e.g. `--pylint`).

        This must never fail the run.
        """
        try:
            self.run(
                "bash -lc "
                + shlex.quote(
                    "set -e\n"
                    "SHIMS_DIR='/tmp/r2egym_shims'\n"
                    "mkdir -p \"$SHIMS_DIR\" 2>/dev/null || true\n"
                    "\n"
                    "# Pin stdlib `json` even when the repo has a top-level `json/` dir.\n"
                    "if [ ! -f \"$SHIMS_DIR/sitecustomize.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/sitecustomize.py\" <<'PY'\n"
                    "from __future__ import annotations\n"
                    "\n"
                    "import os\n"
                    "import sys\n"
                    "\n"
                    "def _real(p: str) -> str:\n"
                    "    try:\n"
                    "        return os.path.realpath(p)\n"
                    "    except Exception:\n"
                    "        return p\n"
                    "\n"
                    "repo_root = (os.environ.get('REPO_ROOT') or '').strip()\n"
                    "repo_root = _real(repo_root) if repo_root else ''\n"
                    "orig = list(sys.path)\n"
                    "try:\n"
                    "    sys.path[:] = [\n"
                    "        p\n"
                    "        for p in sys.path\n"
                    "        if p not in ('', '.') and (not repo_root or _real(p) != repo_root)\n"
                    "    ]\n"
                    "    import json as _stdlib_json  # noqa: F401\n"
                    "finally:\n"
                    "    sys.path[:] = orig\n"
                    "PY\n"
                    "fi\n"
                    "\n"
                    "# Python 3.11+ removed the stdlib `symbol` module; provide a shim.\n"
                    "if [ ! -f \"$SHIMS_DIR/symbol.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/symbol.py\" <<'PY'\n"
                    "# Auto-generated shim for Python 3.11+ (stdlib symbol module removed)\n"
                    "from lib2to3.pygram import python_symbols as _py_syms\n"
                    "for _n in dir(_py_syms):\n"
                    "    if not _n.startswith('_'):\n"
                    "        globals()[_n] = getattr(_py_syms, _n)\n"
                    "sym_name = {getattr(_py_syms, _n): _n for _n in dir(_py_syms) if not _n.startswith('_')}\n"
                    "PY\n"
                    "fi\n"
                    "\n"
                    "# Minimal pytest shim plugin for repos that expect custom options.\n"
                    "if [ ! -f \"$SHIMS_DIR/r2egym_pytest_shims.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/r2egym_pytest_shims.py\" <<'PY'\n"
                    "def pytest_addoption(parser):\n"
                    "    # Best-effort: avoid crashing if the option already exists.\n"
                    "    try:\n"
                    "        parser.addoption(\n"
                    "            \"--pylint\",\n"
                    "            action=\"store_true\",\n"
                    "            default=False,\n"
                    "            help=\"(r2egym shim) present for repos whose conftest calls getoption('--pylint')\",\n"
                    "        )\n"
                    "    except Exception:\n"
                    "        pass\n"
                    "PY\n"
                    "fi\n"
                ),
                timeout=20,
                workdir="/",
            )
        except Exception as e:
            self.logger.error(f"Failed to ensure python shims (ignored): {repr(e)}")

    def _ensure_r2e_tests_conftest_shim(self) -> None:
        """
        Best-effort: ensure `<repo>/r2e_tests/conftest.py` exists with a minimal
        `mocker` fixture.

        Some images do not ship `pytest-mock`, but their synthetic tests expect
        the `mocker` fixture. We only create this shim when the file is missing.
        """
        try:
            repo_root = str(self.repo_path or "").strip()
            if not repo_root:
                return
            self.run(
                "bash -lc "
                + shlex.quote(
                    "set -e\n"
                    f"REPO_ROOT={shlex.quote(repo_root)}\n"
                    "TESTS_DIR=\"$REPO_ROOT/r2e_tests\"\n"
                    "if [ ! -d \"$TESTS_DIR\" ]; then exit 0; fi\n"
                    "if [ -f \"$TESTS_DIR/conftest.py\" ]; then exit 0; fi\n"
	                    "cat > \"$TESTS_DIR/conftest.py\" <<'PY'\n"
	                    "from __future__ import annotations\n"
	                    "\n"
	                    "import pytest\n"
	                    "from unittest import mock\n"
	                    "\n"
	                    "try:\n"
	                    "    from pytest_mock.plugin import MockerFixture  # type: ignore\n"
	                    "except Exception:\n"
	                    "    try:\n"
	                    "        from pytest_mock import MockerFixture  # type: ignore\n"
	                    "    except Exception:\n"
	                    "        MockerFixture = None\n"
	                    "\n"
	                    "\n"
	                    "class _PatchProxy:\n"
	                    "    def __init__(self, owner):\n"
	                    "        self._owner = owner\n"
	                    "\n"
	                    "    def __call__(self, *args, **kwargs):\n"
	                    "        return self._owner._start(mock.patch(*args, **kwargs))\n"
	                    "\n"
	                    "    def object(self, *args, **kwargs):\n"
	                    "        return self._owner._start(mock.patch.object(*args, **kwargs))\n"
	                    "\n"
	                    "    def dict(self, *args, **kwargs):\n"
	                    "        return self._owner._start(mock.patch.dict(*args, **kwargs))\n"
	                    "\n"
	                    "    def multiple(self, *args, **kwargs):\n"
	                    "        return self._owner._start(mock.patch.multiple(*args, **kwargs))\n"
	                    "\n"
	                    "\n"
	                    "class _SimpleMocker:\n"
	                    "    def __init__(self):\n"
	                    "        self._patchers = []\n"
	                    "        self.patch = _PatchProxy(self)\n"
	                    "\n"
	                    "        # Common unittest.mock shortcuts expected in tests.\n"
	                    "        self.Mock = mock.Mock\n"
	                    "        self.MagicMock = mock.MagicMock\n"
	                    "        self.AsyncMock = getattr(mock, 'AsyncMock', mock.MagicMock)\n"
	                    "        self.ANY = mock.ANY\n"
	                    "        self.call = mock.call\n"
	                    "        self.sentinel = mock.sentinel\n"
	                    "        self.create_autospec = mock.create_autospec\n"
	                    "\n"
	                    "    def _start(self, patcher):\n"
	                    "        self._patchers.append(patcher)\n"
	                    "        return patcher.start()\n"
	                    "\n"
	                    "    def spy(self, obj, name):\n"
	                    "        original = getattr(obj, name)\n"
	                    "        return self.patch.object(obj, name, wraps=original)\n"
	                    "\n"
	                    "    def stub(self, *args, **kwargs):\n"
	                    "        return mock.MagicMock(*args, **kwargs)\n"
	                    "\n"
	                    "    def stopall(self):\n"
	                    "        for p in reversed(self._patchers):\n"
	                    "            try:\n"
	                    "                p.stop()\n"
	                    "            except Exception:\n"
	                    "                pass\n"
	                    "        self._patchers = []\n"
	                    "\n"
	                    "\n"
	                    "@pytest.fixture\n"
	                    "def mocker(request):\n"
	                    "    if MockerFixture is not None:\n"
	                    "        m = MockerFixture(request)\n"
	                    "    else:\n"
	                    "        m = _SimpleMocker()\n"
	                    "    try:\n"
	                    "        yield m\n"
	                    "    finally:\n"
	                    "        try:\n"
	                    "            m.stopall()\n"
	                    "        except Exception:\n"
	                    "            pass\n"
	                    "PY\n"
	                ),
	                timeout=10,
	                workdir="/",
	            )
        except Exception as e:
            self.logger.error(f"Failed to ensure r2e_tests conftest shim (ignored): {repr(e)}")

    def _ensure_repo_resource_shims(self) -> None:
        """
        Best-effort compatibility shims for test resource paths.

        Some repos' test helpers build resource paths relative to the test file's
        directory (via `__file__` / `inspect`), and our synthetic `r2e_tests`
        location can change that base. When that happens, tests can look for
        resources under paths like `/bzt/...`.

        NOTE: some repos expect a top-level `json/` resource directory (e.g. Taurus),
        but that can shadow the stdlib `json` module (PEP 420 namespace packages).
        We only create such shims for known repos, and rely on `sitecustomize.py`
        under `/tmp/r2egym_shims` to pin stdlib `json` for harness/agent commands.

        These shims are only applied when:
        - the target exists, and
        - the expected path does not already exist.
        """
        try:
            self.run(
                    "bash -lc "
                    + shlex.quote(
                        "set -e\n"
                        f"REPO_ROOT={shlex.quote(self.repo_path)}\n"
                        f"REPO_NAME={shlex.quote(str(self.repo_name))}\n"
                        "if [ ! -d \"$REPO_ROOT\" ]; then exit 0; fi\n"
                        "\n"
                        "# 1) If code resolves to /bzt/... but the repo stores bzt/ under the repo root.\n"
                        "if [ -d \"$REPO_ROOT/bzt\" ] && [ ! -e /bzt ]; then\n"
                        "  ln -sfn \"$REPO_ROOT/bzt\" /bzt || true\n"
                        "fi\n"
                        "\n"
                        "# 2) Some repos assume `/testdata/...` exists (e.g. dulwich).\n"
                        "if [ -d \"$REPO_ROOT/testdata\" ] && [ ! -e /testdata ]; then\n"
                        "  ln -sfn \"$REPO_ROOT/testdata\" /testdata || true\n"
                        "fi\n"
                        "if [ -d \"$REPO_ROOT/tests/testdata\" ] && [ ! -e /testdata ]; then\n"
                        "  ln -sfn \"$REPO_ROOT/tests/testdata\" /testdata || true\n"
                        "fi\n"
                        "\n"
                        "# 3) If synthetic tests run from r2e_tests but non-Python fixtures live\n"
                        "# under tests/, copy common resource directories into r2e_tests.\n"
                        "#\n"
                        "# NOTE: do not symlink into r2e_tests: other parts of the pipeline remove\n"
                        "# symlinks under r2e_tests to avoid recursion loops.\n"
                        "if [ -d \"$REPO_ROOT/r2e_tests\" ] && [ -d \"$REPO_ROOT/tests\" ]; then\n"
                        "  for d in static resources test_data test_files multipart missions yaml json data grammars; do\n"
                        "    if [ -e \"$REPO_ROOT/tests/$d\" ] && [ ! -e \"$REPO_ROOT/r2e_tests/$d\" ]; then\n"
                        "      cp -a \"$REPO_ROOT/tests/$d\" \"$REPO_ROOT/r2e_tests/$d\" 2>/dev/null || true\n"
                        "    fi\n"
                        "  done\n"
                        "  if command -v find >/dev/null 2>&1; then\n"
                        "    find \"$REPO_ROOT/tests\" -maxdepth 2 -type f -name '*.lark' -print0 2>/dev/null | while IFS= read -r -d '' f; do\n"
                        "      b=\"$(basename \"$f\")\"\n"
                        "      if [ -n \"$b\" ] && [ ! -e \"$REPO_ROOT/r2e_tests/$b\" ]; then\n"
                        "        cp -f \"$f\" \"$REPO_ROOT/r2e_tests/$b\" 2>/dev/null || true\n"
                        "      fi\n"
                        "    done\n"
                        "  fi\n"
                        "fi\n"
                        "\n"
                        "# 4) Repo-specific shims.\n"
                        "case \"$REPO_NAME\" in\n"
                          "  *taurus*|*Taurus*)\n"
                        "    # Taurus test resources are often under tests/{json,yaml,jmeter,data}.\n"
                        "    for d in json yaml jmeter data locust; do\n"
                        "      if [ -d \"$REPO_ROOT/tests/$d\" ] && [ ! -e \"$REPO_ROOT/$d\" ]; then\n"
                        "        ln -sfn \"$REPO_ROOT/tests/$d\" \"$REPO_ROOT/$d\" || true\n"
                        "      fi\n"
                        "    done\n"
                        "    ;;\n"
                        "  *lark*|*Lark*)\n"
                        "    # lark-parser fixtures referenced by relative paths (e.g. grammars/ab.lark).\n"
                        "    if [ -d \"$REPO_ROOT/tests/grammars\" ] && [ ! -e \"$REPO_ROOT/grammars\" ]; then\n"
                        "      ln -sfn \"$REPO_ROOT/tests/grammars\" \"$REPO_ROOT/grammars\" || true\n"
                        "    fi\n"
                        "    if command -v find >/dev/null 2>&1; then\n"
                        "      find \"$REPO_ROOT/tests\" -maxdepth 3 -name '*.lark' -print0 2>/dev/null | while IFS= read -r -d '' f; do\n"
                        "        b=\"$(basename \"$f\")\"\n"
                        "        if [ -n \"$b\" ] && [ ! -e \"$REPO_ROOT/$b\" ]; then\n"
                        "          ln -s \"$f\" \"$REPO_ROOT/$b\" 2>/dev/null || true\n"
                        "        fi\n"
                        "      done\n"
                        "    fi\n"
                        "    ;;\n"
                        "esac\n"
                    ),
                    timeout=10,
                    workdir="/",
                )
        except Exception as e:
            self.logger.error(f"Failed to create repo resource shims (ignored): {repr(e)}")

    def _install_harness_tool_overrides(self) -> None:
        """
        Best-effort: copy harness-managed tool scripts into the container.

        Some images were built with older or missing versions of r2egym tools,
        which can cause avoidable pipeline failures (e.g., missing `execute_bash`,
        `search` argparse mismatches, `/workspace/workspace` path assumptions).
        We install the current workspace version of key tools into a
        PATH-preferred location.

        This must never fail the run.
        """
        try:
            local_tools_dir = Path(__file__).resolve().parent.parent / "tools"
            tool_names = [
                "execute_bash",
                "file_editor",
                "search",
                "finish",
                "submit",
                "search_dir",
                "str_replace_editor",
            ]
            local_tools: dict[str, Path] = {}
            for tool_name in tool_names:
                tool_path = local_tools_dir / f"{tool_name}.py"
                if tool_path.is_file():
                    local_tools[tool_name] = tool_path
            if not local_tools:
                return

            # Prefer the venv bin dir, since it appears first in DOCKER_PATH.
            # Fall back to other common bin dirs.
            candidates = [
                "/root/.venv/bin",
                "/env/.venv/bin",
                "/root/.local/bin",
                "/usr/local/bin",
            ]
            for dest_dir in candidates:
                try:
                    self.run(
                        "bash -lc " + shlex.quote(f"mkdir -p {shlex.quote(dest_dir)}"),
                        timeout=10,
                        workdir="/",
                    )
                except Exception:
                    continue
                for tool_name, tool_path in local_tools.items():
                    dest = f"{dest_dir}/{tool_name}"
                    try:
                        self.copy_to_container(str(tool_path), dest)
                        self.run(
                            "bash -lc " + shlex.quote(f"chmod +x {shlex.quote(dest)}"),
                            timeout=10,
                            workdir="/",
                        )
                    except Exception:
                        continue
        except Exception as e:
            self.logger.error(f"Failed to install harness tool overrides (ignored): {repr(e)}")

    def _start_kubernetes_pod(
        self, docker_image: str, command: str, pod_name: str, **docker_kwargs
    ):
        """
        Starts or connects to a Kubernetes pod with the specified configuration.

        If a pod with the given name already exists, it attempts to connect to it.
        Otherwise, it creates a new pod based on the provided image, command,
        and environment variables, then waits for it to reach the 'Running' state.

        Args:
            docker_image: The Docker image to use for the pod's container.
            command: The command to run inside the container.
            pod_name: The desired name for the Kubernetes pod.
            **docker_kwargs: Additional keyword arguments. Currently used to extract
                             'environment' variables for the pod spec.

        Raises:
            kubernetes.client.ApiException: If there's an error interacting with the
                                           Kubernetes API (other than 404 Not Found
                                           when checking existence).
            RuntimeError: If the pod fails to reach the 'Running' state after creation.
        """
        not_found_error = None
        try:
            # Check if the pod already exists
            self.container = self.client.read_namespaced_pod(
                name=pod_name, namespace=DEFAULT_NAMESPACE, _request_timeout=60,
            )
            self.logger.info(f"Found existing Kubernetes pod: {pod_name}")
            return
        except client.ApiException as e:
            not_found_error = e

        if not_found_error.status != 404:
            self.logger.error(
                f"Error checking Kubernetes pod '{pod_name}' status: {not_found_error}. Check Kubernetes configuration and permissions."
            )
            raise not_found_error

        env_vars = {"PATH": DOCKER_PATH, **docker_kwargs.get("environment", {})}
        env_spec = [{"name": k, "value": str(v)} for k, v in env_vars.items()]
        pod_body = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": pod_name},
            "spec": {
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": pod_name,
                        "image": docker_image,
                        "command": ["/bin/sh", "-c"],
                        "args": [command] if isinstance(command, str) else command,
                        "stdin": True,
                        "tty": True,
                        "env": env_spec,
                        "resources": {
                            "requests": {"cpu": "1", "memory": "1Gi"},
                        },
                    }
                ],
                "imagePullSecrets": [{"name": "dockerhub-pro"}],
                "nodeSelector": {"karpenter.sh/nodepool": "bigcpu-standby"},
                "tolerations": [
                    {
                        "key": "node.kubernetes.io/disk-pressure",
                        "operator": "Exists",
                        "effect": "NoExecute",
                        "tolerationSeconds": 10800
                    }
                ],
            },
        }

        # Create the Pod with retry logic & efficiently monitor with K8 Watch
        max_retries = 5
        backoff = 5  # seconds
        pod = None
        for attempt in range(1, max_retries + 1):
            try:
                pod = self.client.create_namespaced_pod(
                    namespace=DEFAULT_NAMESPACE, body=pod_body, _request_timeout=120,
                )
                break  # success
            except client.ApiException as e:
                # Retry on API-server throttling or transient errors
                if e.status in (409, 429, 500, 503):
                    self.logger.warning(
                        f"Transient Kubernetes error {e.status} while creating pod "
                        f"'{pod_name}' (attempt {attempt}/{max_retries}); "
                        f"retrying in {backoff}s"
                    )
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                    continue
                # Non-retryable error → propagate
                self.logger.error(f"Failed to create Kubernetes pod '{pod_name}': {e}")
                raise
        else:
            raise RuntimeError(
                f"Exceeded retry limit ({max_retries}) while creating pod '{pod_name}'."
            )

        try:
            rv = pod.metadata.resource_version
            w = watch.Watch()
            stream = w.stream(
                self.client.list_namespaced_pod,
                namespace=DEFAULT_NAMESPACE,
                field_selector=f"metadata.name={pod_name}",
                resource_version=rv,
                timeout_seconds=1200,  # 10 minutes timeout instead of 1 hour
            )
            start_time = time.time()
            for event in stream:
                obj = event["object"]
                phase = obj.status.phase
                if time.time() - start_time > 1200:
                    w.stop()
                    raise RuntimeError(f"Kubernetes pod '{pod_name}' timed out after 1200 seconds.")
                # self.logger.info(f"Event {event['type']} → pod.phase={phase}")
                if phase == "Running":
                    self.logger.info(f"Kubernetes pod '{pod_name}' is Running.")
                    w.stop()
                    break
                if phase in ["Failed", "Succeeded", "Unknown"]:
                    w.stop()
                    raise RuntimeError(
                        f"Kubernetes pod '{pod_name}' entered terminal phase '{phase}'."
                    )
            self.container = pod
        except client.ApiException as create_error:
            self.logger.error(
                f"Failed to create Kubernetes pod '{pod_name}': {create_error}"
            )
            raise create_error
        except Exception as e:
            # Handle watch timeout or other errors
            self.logger.error(f"Error waiting for pod to start: {e}")
            # Check pod status directly as fallback
            try:
                pod_status = self.client.read_namespaced_pod(
                    name=pod_name, namespace=DEFAULT_NAMESPACE, _request_timeout=60,
                )
                if pod_status.status.phase == "Running":
                    self.logger.info(f"Pod '{pod_name}' is running (verified after watch error)")
                    self.container = pod_status
                else:
                    self.logger.warning(f"Pod '{pod_name}' is in state {pod_status.status.phase}")
                    raise RuntimeError(f"Pod '{pod_name}' failed to reach Running state: {pod_status.status.phase}")
            except Exception as status_error:
                self.logger.error(f"Failed to check pod status after watch error: {status_error}")
                raise RuntimeError(f"Failed to verify pod status: {status_error}")

    def start_container(
        self, docker_image: str, command: str, ctr_name: str, **docker_kwargs
    ):
        def _docker_exec_smoke_test() -> bool:
            if not self.container:
                return False
            try:
                res = self.container.exec_run(
                    cmd=["/bin/sh", "-c", "true"],
                    workdir="/",
                    stdout=True,
                    stderr=True,
                    environment={"PATH": DOCKER_PATH},
                )
                return getattr(res, "exit_code", 1) == 0
            except Exception:
                return False

        def _docker_start_keepalive() -> None:
            keepalive_kwargs = dict(docker_kwargs)
            keepalive_kwargs["entrypoint"] = "/bin/sh"
            self.container = self.client.containers.run(
                docker_image,
                ["-c", "while true; do sleep 3600; done"],
                name=ctr_name,
                detach=True,
                tty=True,
                stdin_open=True,
                **keepalive_kwargs,
            )

        # Start or reuse a container
        try:
            if self.backend == "docker":
                containers = self.client.containers.list(
                    all=True, filters={"name": ctr_name}
                )
                if containers:
                    self.container = next(
                        (c for c in containers if getattr(c, "name", None) == ctr_name),
                        containers[0],
                    )
                    try:
                        self.container.reload()
                    except Exception:
                        pass
                    if self.container.status != "running":
                        self.container.start()
                else:
                    self.container = self.client.containers.run(
                        docker_image,
                        command,
                        name=ctr_name,
                        detach=True,
                        tty=True,
                        stdin_open=True,
                        # environment={"PATH": "/commands"},
                        **docker_kwargs,
                    )

                # Some images use ENTRYPOINT ["/bin/sh"]. When we pass a
                # non-shell command (e.g. ["/bin/bash","-l"]) Docker runs
                # `/bin/sh /bin/bash -l`, which exits immediately and causes
                # subsequent `exec` calls to fail with 409 Conflict.
                try:
                    self.container.reload()
                except Exception:
                    pass
                if self.container.status != "running" or not _docker_exec_smoke_test():
                    self.logger.warning(
                        "Container %s not running/execable (status=%s); restarting with keepalive entrypoint",
                        ctr_name,
                        getattr(self.container, "status", "unknown"),
                    )
                    try:
                        self.container.remove(force=True)
                    except Exception:
                        pass
                    _docker_start_keepalive()
            elif self.backend == "kubernetes":
                self._start_kubernetes_pod(
                    docker_image, command, ctr_name, **docker_kwargs
                )
        except Exception as e:
            print("Container start error:", repr(e))
            self.stop_container()
            return

    def _stop_kubernetes_pod(self):
        try:
            self.client.delete_namespaced_pod(
                name=self.container_name,
                namespace=DEFAULT_NAMESPACE,
                body=kubernetes.client.V1DeleteOptions(grace_period_seconds=0),
                _request_timeout=60,
            )

            w = watch.Watch()
            stream = w.stream(
                self.client.list_namespaced_pod,
                namespace=DEFAULT_NAMESPACE,
                field_selector=f"metadata.name={self.container_name}",
                timeout_seconds=60,  # 1 minute timeout instead of indefinite
            )

            deletion_confirmed = False
            for event in stream:
                if event["type"] == "DELETED":
                    self.logger.info(f"Kubernetes pod {self.container_name} deleted.")
                    deletion_confirmed = True
                    w.stop()
                    break
            
            # If watch times out without seeing deletion, verify pod is gone
            if not deletion_confirmed:
                try:
                    # Check if pod still exists
                    self.client.read_namespaced_pod(
                        name=self.container_name, namespace=DEFAULT_NAMESPACE
                    )
                    self.logger.warning(
                        f"Watch timed out but pod {self.container_name} still exists. Forcing deletion."
                    )
                    # Try deleting again with force
                    self.client.delete_namespaced_pod(
                        name=self.container_name,
                        namespace=DEFAULT_NAMESPACE,
                        body=kubernetes.client.V1DeleteOptions(
                            grace_period_seconds=0,
                            force=True
                        ),
                    )
                except kubernetes.client.rest.ApiException as e:
                    if e.status == 404:
                        # Pod is gone, which is what we want
                        self.logger.info(f"Confirmed pod {self.container_name} is deleted.")
                    else:
                        # Some other API error
                        self.logger.error(f"Error checking pod status after timeout: {e}")
        except kubernetes.client.rest.ApiException as e:
            if e.status == 404:
                # Pod already deleted, ignore
                self.logger.info(
                    f"Kubernetes pod '{self.container_name}' not found, likely already deleted."
                )
            else:
                # Log other K8s API errors during deletion
                self.logger.error(
                    f"Error deleting Kubernetes pod '{self.container_name}': {e}"
                )
                raise e  # Re-raise unexpected errors

    def stop_container(self):
        try:
            if self.container:
                if self.backend == "docker":
                    self.container.stop()
                    self.container.remove()
                elif self.backend == "kubernetes":
                    self._stop_kubernetes_pod()
        except Exception as e:
            print("Container stop/delete error:", repr(e))
    
    def reset_swesmith_tests(self):
        f2p_files = list(set([x.split("::", 1)[0] for x in self.ds[FAIL_TO_PASS]]))
        p2p_files = list(set([x.split("::", 1)[0] for x in self.ds[PASS_TO_PASS]]))
        all_files = list(set(f2p_files + p2p_files))
        all_files = [f for f in all_files if 
             os.path.basename(f).startswith('test_') and os.path.basename(f).endswith('.py') or
             os.path.basename(f).endswith('_test.py')]
        commit_id = self.ds['base_commit']
        reset_command = (
            f'printf "%s\\n" {" ".join(all_files)} | '
            f'xargs -n1 -I{{}} git checkout {commit_id} -- "{{}}" 2>/dev/null'
        )
        self.run(reset_command)

    def setup_env_swesmith(self):
        try:
            commit_id = self.ds['base_commit']
            self.run("git fetch")
            self.run(f"git checkout {commit_id}")
            # Setup the run_test.sh script for subsequent testing.  
            test_command, _ = get_test_command(self.ds)
            eval_script_content = "\n".join(
                [
                    "#!/bin/bash",
                    "set -uxo pipefail",
                    "source /opt/miniconda3/bin/activate",
                    f"conda activate testbed",
                    f"cd testbed/",
                    f": '>>>>> Start Test Output'",
                    test_command,
                    f": '>>>>> End Test Output'",
                ]
            ) + "\n"
            
            with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.sh') as temp_file:
                temp_file.write(eval_script_content)
                temp_file.flush()  # Ensure content is written to disk
                temp_file_path = temp_file.name
            
            # Copy the file to container and clean up
            self.copy_to_container(temp_file_path, "/run_tests.sh")
            os.unlink(temp_file_path)  # Clean up the temporary file
            
            self.run("chmod +x /run_tests.sh")

            # Ensure can call and execute the tools in /usr/local/bin.
            self.run(f"ln -s /opt/miniconda3/envs/testbed /root/.venv")
            self.run('echo \'export PATH="/usr/local/bin:$PATH"\' >> ~/.bashrc')
            self.run("python -m pip install chardet")
            self._install_harness_tool_overrides()
            self._ensure_repo_path_aliases()
        except Exception as e:
            self.logger.error(f"Error setting up environment: {repr(e)}")

    def setup_env_swebench(self):
        try:
            # make the run_tests.sh executable
            self.run("chmod +x /run_tests.sh")

            # # move all skip files (if present) to /root
            # for skip_file in SKIP_FILES:
            #     self.run(f"mv {self.repo_path}/{skip_file} {self.alt_path}/{skip_file}")
            self.alt_path = (
                "/"  # the run_test is in the "/" directory for swebench dockers
            )

            # make symlink of conda env to /root/.venv
            self.run(f"ln -s /opt/miniconda3/envs/testbed /root/.venv")

            # install required packages TODO: check if working
            # self.run(
            #     "python -m pip install tree-sitter==0.20.4 tree_sitter_languages==1.10.2"
            # )
            self.run("python -m pip install chardet")
            # sudo apt-get install patchutils
            # self.run("apt-get update")
            # self.run("apt-get install -y patchutils")
            self._install_harness_tool_overrides()
            self._ensure_repo_path_aliases()
        except Exception as e:
            self.logger.error(
                f"Error setting up environment: {repr(e)} @ {self.docker_image}"
            )

    def setup_env(self):
        if self.swebench_verified:
            return self.setup_env_swebench()
        elif self.swesmith:
            return self.setup_env_swesmith()

        try:
            def _parse_repo_map_env(var_name: str) -> dict[str, Any]:
                raw = (os.environ.get(var_name) or "").strip()
                if not raw:
                    return {}
                try:
                    obj = json.loads(raw)
                except Exception:
                    return {}
                return obj if isinstance(obj, dict) else {}

            def _get_repo_scoped_list(
                *, ds_key: str, env_key: str, env_repo_map_key: str
            ) -> list[str]:
                # Priority: ds row -> repo-scoped env JSON -> global env CSV
                out: list[str] = []
                try:
                    v = self.ds.get(ds_key)
                    if isinstance(v, list):
                        out = [str(x).strip() for x in v if isinstance(x, str) and x.strip()]
                    elif isinstance(v, str) and v.strip():
                        out = [v.strip()]
                except Exception:
                    out = []
                if out:
                    return out

                repo_map = _parse_repo_map_env(env_repo_map_key)
                repo_name = str(self.repo_name or "")
                for key in (repo_name, repo_name.lower(), repo_name.upper()):
                    v = repo_map.get(key)
                    if isinstance(v, list):
                        out = [str(x).strip() for x in v if isinstance(x, str) and x.strip()]
                        break
                    if isinstance(v, str) and v.strip():
                        out = [v.strip()]
                        break
                if out:
                    return out

                raw = (os.environ.get(env_key) or "").strip()
                if not raw:
                    return []
                parts = [x.strip() for x in re.split(r"[,\n]+", raw) if x.strip()]
                return parts

            def _get_repo_scoped_bash(*, ds_key: str, env_key: str, env_repo_map_key: str) -> str:
                try:
                    v = self.ds.get(ds_key)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
                except Exception:
                    pass
                repo_map = _parse_repo_map_env(env_repo_map_key)
                repo_name = str(self.repo_name or "")
                for key in (repo_name, repo_name.lower(), repo_name.upper()):
                    v = repo_map.get(key)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
                return (os.environ.get(env_key) or "").strip()

            # Optional: copy a mounted repo snapshot into the working directory.
            #
            # This is primarily used when we want to reuse a shared "quarter-env"
            # image (which contains /env/.venv but no repo checkout) without
            # bind-mounting the repo as the writable workdir (which would persist
            # agent edits to the host filesystem).
            repo_src_path = None
            try:
                if isinstance(self.ds, dict):
                    repo_src_path = self.ds.get("repo_src_path") or self.ds.get("repo_mount_path")
            except Exception:
                repo_src_path = None

            if repo_src_path and isinstance(self.ds, dict) and self.ds.get("repo_copy_on_start"):
                self.logger.info(
                    "Copying repo into container workdir: src=%s dst=%s",
                    repo_src_path,
                    self.repo_path,
                )
                try:
                    self.run(f"mkdir -p {self.repo_path}", timeout=30, workdir="/")
                    # Best-effort cleanup of destination.
                    self.run(
                        f"rm -rf {self.repo_path}/* {self.repo_path}/.[!.]* {self.repo_path}/..?* 2>/dev/null || true",
                        timeout=60,
                        workdir="/",
                    )
                    copy_timeout = 600
                    try:
                        copy_timeout = int(self.ds.get("repo_copy_timeout", 600))
                    except Exception:
                        copy_timeout = 600
                    self.run(
                        f"cp -a {repo_src_path}/. {self.repo_path}/",
                        timeout=max(60, copy_timeout),
                        workdir="/",
                    )
                    # Git safety for newer git versions.
                    self.run(
                        f"git config --global --add safe.directory {self.repo_path} || true",
                        timeout=10,
                        workdir="/",
                    )

                    # Some repo snapshots (or copy paths) may not include .git.
                    # The agent tooling expects git for patch/diff workflows, so
                    # initialize a minimal repo if missing.
                    self._ensure_git_baseline(self.repo_path)
                except Exception as e:
                    self.logger.error(f"Error copying repo snapshot into container: {repr(e)}")

            # Optional: bootstrap a repo checkout from remote metadata when the image
            # doesn't already contain a repo and no snapshot was mounted.
            #
            # This is primarily useful when running from shared "quarter-env" images
            # that only ship /env/.venv and rely on runtime repo hydration.
            try:
                repo_clone_on_start: bool | None = None
                repo_url: str | None = None
                base_commit: str | None = None
                if isinstance(self.ds, dict):
                    repo_clone_on_start = self.ds.get("repo_clone_on_start")
                    repo_url = (
                        self.ds.get("repo_url")
                        or self.ds.get("repo_clone_url")
                        or self.ds.get("git_url")
                        or self.ds.get("git_remote")
                    )
                    base_commit = (
                        self.ds.get("base_commit")
                        or self.ds.get("environment_setup_commit")
                        or self.ds.get("base_commit_hash")
                        or self.ds.get("base_sha")
                        or self.ds.get("repo_commit")
                    )
                    if not repo_url:
                        repo_full_name = self.ds.get("repo")
                        if isinstance(repo_full_name, str) and repo_full_name.count("/") == 1:
                            repo_url = f"https://github.com/{repo_full_name}.git"

                # Default behavior: only attempt clone when we have enough metadata.
                if repo_clone_on_start is None:
                    repo_clone_on_start = bool(repo_url and base_commit)

                if repo_clone_on_start and repo_url and base_commit:
                    self.logger.info(
                        "Bootstrapping repo checkout (best-effort): %s @ %s -> %s",
                        repo_url,
                        base_commit,
                        self.repo_path,
                    )
                    self.run(
                        "bash -lc "
                        + shlex.quote(
                            "set -e\n"
                            f"mkdir -p '{self.repo_path}'\n"
                            f"cd '{self.repo_path}'\n"
                            "git config --global --add safe.directory '*' >/dev/null 2>&1 || true\n"
                            "\n"
                            "# If the repo already exists (git checkout baked into the image), do nothing.\n"
                            "if [ -d .git ] && [ -f .git/HEAD ]; then\n"
                            "  exit 0\n"
                            "fi\n"
                            "\n"
                            "# If the workdir is empty (or only has .git from a prior partial init), fetch and checkout.\n"
                            "EMPTY=1\n"
                            "if [ -n \"$(find . -mindepth 1 -maxdepth 1 ! -name .git -print -quit 2>/dev/null)\" ]; then EMPTY=0; fi\n"
                            "if [ \"$EMPTY\" = '1' ]; then\n"
                            "  rm -rf ./* .[!.]* .??* 2>/dev/null || true\n"
                            "  git init >/dev/null\n"
                            f"  git remote remove origin >/dev/null 2>&1 || true\n"
                            f"  git remote add origin {shlex.quote(repo_url)}\n"
                            f"  git fetch --depth 1 origin {shlex.quote(base_commit)}\n"
                            "  git checkout FETCH_HEAD\n"
                            "  git config user.email 'r2egym@local' || true\n"
                            "  git config user.name 'r2egym' || true\n"
                            "fi\n"
                        ),
                        timeout=900,
                        workdir="/",
                    )
            except Exception as e:
                self.logger.error(f"Repo bootstrap failed (ignored): {repr(e)}")

            # Provide stable `/testbed` and `/workspace` aliases for the repo root.
            # This prevents failures when tools/agents hardcode one of the two roots,
            # and avoids common self-referential symlink loops.
            self._ensure_repo_path_aliases()

            # Ensure the repo workdir is a git repo even for final Docker Hub images
            # that intentionally omit `.git`. This keeps `get_patch()` reliable.
            self._ensure_git_baseline(self.repo_path)

            # Some outputs/repos directories may not persist the r2e_tests folder
            # on disk; in that case, reconstruct it from the dataset metadata.
            try:
                if isinstance(self.ds, dict):
                    codes = self.ds.get("test_file_codes")
                    names = self.ds.get("test_file_names")
                else:
                    codes = None
                    names = None
            except Exception:
                codes = None
                names = None

            # R2E-Gym style: always run synthetic tests from `<repo>/r2e_tests`.
            # Intentionally ignore any "original path" metadata (e.g. test_file_paths):
            # it is occasionally wrong and can corrupt the repo if used to copy tests
            # back into arbitrary locations.

            # Pass synthetic test filenames into the harness runner so we can
            # explicitly invoke them even if a repo's pytest config overrides
            # default discovery patterns.
            test_names_b64 = ""
            test_patch_paths_b64 = ""
            try:
                def _sanitize_test_name(p: object) -> str | None:
                    if not isinstance(p, str):
                        return None
                    p = p.strip().replace("\\", "/")
                    while p.startswith("./"):
                        p = p[2:]
                    p = p.lstrip("/")
                    if p.startswith("r2e_tests/"):
                        p = p[len("r2e_tests/") :]
                    if not p or p.startswith("../") or p == "..":
                        return None
                    parts = [seg for seg in p.split("/") if seg]
                    if not parts or any(seg == ".." for seg in parts):
                        return None
                    return "/".join(parts)

                sanitized_test_names: list[str] = []
                if isinstance(names, list):
                    for raw_name in names:
                        safe_name = _sanitize_test_name(raw_name)
                        if safe_name:
                            sanitized_test_names.append(safe_name)
                if sanitized_test_names:
                    test_names_b64 = base64.b64encode(
                        json.dumps(sanitized_test_names).encode("utf-8")
                    ).decode("ascii")

                # Fallback for PR-style images where `r2e_tests/` is missing:
                # derive test file targets from `ds["test_patch"]` (git diff).
                def _sanitize_repo_rel_path(p: object) -> str | None:
                    if not isinstance(p, str):
                        return None
                    p = p.strip().replace("\\", "/")
                    while p.startswith("./"):
                        p = p[2:]
                    if not p or p == "/dev/null":
                        return None
                    if p.startswith("/") or p.startswith("../") or p == "..":
                        return None
                    parts = [seg for seg in p.split("/") if seg]
                    if not parts or any(seg == ".." for seg in parts):
                        return None
                    return "/".join(parts)

                raw_test_patch = ""
                try:
                    if isinstance(self.ds, dict):
                        v = self.ds.get("test_patch")
                        if isinstance(v, str):
                            raw_test_patch = v
                except Exception:
                    raw_test_patch = ""

                if raw_test_patch.strip():
                    import re

                    cand_paths: list[str] = []
                    for m in re.finditer(
                        r"^diff --git a/(.+?) b/(.+?)\\s*$",
                        raw_test_patch,
                        flags=re.MULTILINE,
                    ):
                        safe = _sanitize_repo_rel_path(m.group(2))
                        if safe and safe.endswith(".py"):
                            cand_paths.append(safe)
                    for m in re.finditer(
                        r"^\\+\\+\\+ b/(.+?)\\s*$",
                        raw_test_patch,
                        flags=re.MULTILINE,
                    ):
                        safe = _sanitize_repo_rel_path(m.group(1))
                        if safe and safe.endswith(".py"):
                            cand_paths.append(safe)

                    seen_paths: set[str] = set()
                    uniq_paths: list[str] = []
                    for p in cand_paths:
                        if p not in seen_paths:
                            seen_paths.add(p)
                            uniq_paths.append(p)
                    if uniq_paths:
                        test_patch_paths_b64 = base64.b64encode(
                            json.dumps(uniq_paths).encode("utf-8")
                        ).decode("ascii")
            except Exception:
                test_names_b64 = ""
                test_patch_paths_b64 = ""

            if (
                isinstance(codes, list)
                and isinstance(names, list)
                and len(codes) == len(names)
                and all(isinstance(x, str) for x in codes)
                and all(isinstance(x, str) for x in names)
            ):
                # Always reconstruct r2e_tests from dataset metadata when provided.
                #
                # Some quarter-env runs can accidentally create a self-referential
                # symlink (e.g. /root/r2e_tests/r2e_tests -> /root/r2e_tests),
                # causing pytest to recurse into r2e_tests/r2e_tests/... and emit
                # many duplicate collection errors. Recreating the directory from
                # scratch is the most robust fix.
                try:
                    with tempfile.TemporaryDirectory(prefix="r2e_tests_") as td:
                        init_path = os.path.join(td, "__init__.py")
                        with open(init_path, "w", encoding="utf-8") as fp:
                            fp.write("")
                        needs_common_stub = any(
                            isinstance(code, str)
                            and (
                                "from .common import" in code
                                or "import r2e_tests.common" in code
                                or "from r2e_tests.common import" in code
                            )
                            for code in codes
                        )
                        wrote_rel_paths: set[str] = set()
                        for code, fname in zip(codes, names):
                            # Normalize names so we don't accidentally create
                            # nested r2e_tests/r2e_tests/... paths.
                            safe_name = (fname or "").strip().lstrip("/").lstrip("./")
                            if safe_name.startswith("r2e_tests/"):
                                safe_name = safe_name[len("r2e_tests/") :]
                            if safe_name.startswith("r2e_tests\\"):
                                safe_name = safe_name[len("r2e_tests\\") :]
                            if not safe_name:
                                continue
                            file_path = os.path.join(td, safe_name)
                            os.makedirs(os.path.dirname(file_path), exist_ok=True)
                            with open(file_path, "w", encoding="utf-8") as fp:
                                fp.write(code)
                            wrote_rel_paths.add(safe_name.replace("\\", "/"))

                        # Minimal `mocker` fixture shim (pytest-mock compatibility).
                        #
                        # Some repos' tests expect the `mocker` fixture from `pytest-mock`,
                        # but the Docker image may not have that plugin installed. Adding a
                        # best-effort shim avoids hard failures like:
                        #   fixture 'mocker' not found
                        #
                        # If the dataset already shipped its own conftest.py, we leave it
                        # untouched.
                        if "conftest.py" not in wrote_rel_paths:
                            conftest_path = os.path.join(td, "conftest.py")
                            with open(conftest_path, "w", encoding="utf-8") as fp:
                                fp.write(
                                    "from __future__ import annotations\n"
                                    "\n"
                                    "import pytest\n"
                                    "from unittest import mock\n"
                                    "\n"
                                    "try:\n"
                                    "    from pytest_mock.plugin import MockerFixture  # type: ignore\n"
                                    "except Exception:\n"
                                    "    try:\n"
                                    "        from pytest_mock import MockerFixture  # type: ignore\n"
                                    "    except Exception:\n"
                                    "        MockerFixture = None\n"
                                    "\n"
                                    "\n"
                                    "class _PatchProxy:\n"
                                    "    def __init__(self, owner):\n"
                                    "        self._owner = owner\n"
                                    "\n"
                                    "    def __call__(self, *args, **kwargs):\n"
                                    "        return self._owner._start(mock.patch(*args, **kwargs))\n"
                                    "\n"
                                    "    def object(self, *args, **kwargs):\n"
                                    "        return self._owner._start(mock.patch.object(*args, **kwargs))\n"
                                    "\n"
                                    "    def dict(self, *args, **kwargs):\n"
                                    "        return self._owner._start(mock.patch.dict(*args, **kwargs))\n"
                                    "\n"
                                    "    def multiple(self, *args, **kwargs):\n"
                                    "        return self._owner._start(mock.patch.multiple(*args, **kwargs))\n"
                                    "\n"
                                    "\n"
                                    "class _SimpleMocker:\n"
                                    "    def __init__(self):\n"
                                    "        self._patchers = []\n"
                                    "        self.patch = _PatchProxy(self)\n"
                                    "\n"
                                    "        # Common unittest.mock shortcuts expected in tests.\n"
                                    "        self.Mock = mock.Mock\n"
                                    "        self.MagicMock = mock.MagicMock\n"
                                    "        self.AsyncMock = getattr(mock, 'AsyncMock', mock.MagicMock)\n"
                                    "        self.ANY = mock.ANY\n"
                                    "        self.call = mock.call\n"
                                    "        self.sentinel = mock.sentinel\n"
                                    "        self.create_autospec = mock.create_autospec\n"
                                    "\n"
                                    "    def _start(self, patcher):\n"
                                    "        self._patchers.append(patcher)\n"
                                    "        return patcher.start()\n"
                                    "\n"
                                    "    def spy(self, obj, name):\n"
                                    "        original = getattr(obj, name)\n"
                                    "        return self.patch.object(obj, name, wraps=original)\n"
                                    "\n"
                                    "    def stub(self, *args, **kwargs):\n"
                                    "        return mock.MagicMock(*args, **kwargs)\n"
                                    "\n"
                                    "    def stopall(self):\n"
                                    "        for p in reversed(self._patchers):\n"
                                    "            try:\n"
                                    "                p.stop()\n"
                                    "            except Exception:\n"
                                    "                pass\n"
                                    "        self._patchers = []\n"
                                    "\n"
                                    "\n"
                                    "@pytest.fixture\n"
                                    "def mocker(request):\n"
                                    "    if MockerFixture is not None:\n"
                                    "        m = MockerFixture(request)\n"
                                    "    else:\n"
                                    "        m = _SimpleMocker()\n"
                                    "    try:\n"
                                    "        yield m\n"
                                    "    finally:\n"
                                    "        try:\n"
                                    "            m.stopall()\n"
                                    "        except Exception:\n"
                                    "            pass\n"
                                )
                            wrote_rel_paths.add("conftest.py")

                        # Compatibility shim: some upstream tests expect a helper
                        # module at `r2e_tests.common`, but the dataset only ships
                        # the main test file(s). Provide a minimal stub that can
                        # dynamically import modules generated under
                        # `<repo>/tests/common` (used by some ctypesgen suites).
                        if needs_common_stub and "common.py" not in wrote_rel_paths:
                            common_path = os.path.join(td, "common.py")
                            with open(common_path, "w", encoding="utf-8") as fp:
                                fp.write(
                                    "from __future__ import annotations\n"
                                    "\n"
                                    "import importlib\n"
                                    "import sys\n"
                                    "from pathlib import Path\n"
                                    "\n"
                                    "_REPO_ROOT = Path(__file__).resolve().parents[1]\n"
                                    "_TESTS_COMMON = _REPO_ROOT / 'tests' / 'common'\n"
                                    "if _TESTS_COMMON.is_dir():\n"
                                    "    p = _TESTS_COMMON.as_posix()\n"
                                    "    if p not in sys.path:\n"
                                    "        sys.path.insert(0, p)\n"
                                    "\n"
                                    "def __getattr__(name: str):\n"
                                    "    if not name or '/' in name or '\\\\' in name or name.startswith('_'):\n"
                                    "        raise AttributeError(name)\n"
                                    "    try:\n"
                                    "        return importlib.import_module(name)\n"
                                    "    except Exception as e:\n"
                                    "        raise AttributeError(name) from e\n"
                                )
                            wrote_rel_paths.add("common.py")

                        # Ensure destination exists, but do NOT delete it: some
                        # tasks rely on non-Python resources shipped under
                        # `r2e_tests/` (e.g. binary fixtures). We only overwrite
                        # the synthetic test files we manage.
                        self.run(
                            "bash -lc "
                            + shlex.quote(
                                "set -e\n"
                                f"if [ -L '{self.alt_path}/r2e_tests' ]; then rm -f '{self.alt_path}/r2e_tests' || true; fi\n"
                                f"mkdir -p '{self.alt_path}/r2e_tests'\n"
                            ),
                            timeout=20,
                            workdir="/",
                        )
                        self.copy_to_container(td, f"{self.alt_path}/r2e_tests")

                        # Remove any accidental nested r2e_tests directory/symlink.
                        self.run(
                            f"rm -rf '{self.alt_path}/r2e_tests/r2e_tests' 2>/dev/null || true",
                            timeout=20,
                            workdir="/",
                        )
                        # Remove any symlinks under r2e_tests (safety against loops).
                        self.run(
                            f"find '{self.alt_path}/r2e_tests' -type l -exec rm -f {{}} + 2>/dev/null || true",
                            timeout=20,
                            workdir="/",
                        )

                        # Keep tests discoverable from the repo root (for relative-path
                        # resource lookups).
                        #
                        # IMPORTANT: prefer a real directory under the repo root.
                        # A symlinked `r2e_tests` breaks `..` path semantics (the kernel
                        # resolves `..` after following the symlink target), and can
                        # cause FileNotFoundError during collection for tests that
                        # build paths via `__file__ + '/../something'`.
                        if self.repo_path != self.alt_path:
                            self.run(
                                "bash -lc "
                                + shlex.quote(
                                    "set -e\n"
                                    f"if [ -L '{self.repo_path}/r2e_tests' ]; then rm -f '{self.repo_path}/r2e_tests' || true; fi\n"
                                    f"mkdir -p '{self.repo_path}/r2e_tests'\n"
                                ),
                                timeout=20,
                                workdir="/",
                            )
                            self.copy_to_container(td, f"{self.repo_path}/r2e_tests")
                            self.run(
                                f"rm -rf '{self.repo_path}/r2e_tests/r2e_tests' 2>/dev/null || true",
                                timeout=20,
                                workdir="/",
                            )
                            self.run(
                                f"find '{self.repo_path}/r2e_tests' -type l -exec rm -f {{}} + 2>/dev/null || true",
                                timeout=20,
                                workdir="/",
                            )
                except Exception as e:
                    self.logger.error(f"Failed to reconstruct r2e_tests: {repr(e)}")

            # Best-effort: recover `r2e_tests/` from the dataset's portable
            # Dockerfile when the image is missing it.
            #
            # PR-style instances embed a compressed `r2e_tests` tarball in the
            # Dockerfile (see `b64 = '...'` in the heredoc). Some Hub images can
            # be missing that extraction due to prior fixups/overwrites. When that
            # happens, tests fail to start with "Missing r2e_tests".
            try:
                has_r2e_tests = False
                try:
                    out, _ = self.run(
                        "bash -lc "
                        + shlex.quote(
                            f"if [ -d '{self.repo_path}/r2e_tests' ] || [ -d '{self.alt_path}/r2e_tests' ] || [ -d /r2e_tests ]; then echo 1; else echo 0; fi"
                        ),
                        timeout=10,
                        workdir="/",
                    )
                    has_r2e_tests = out.strip() == "1"
                except Exception:
                    has_r2e_tests = False

                if not has_r2e_tests and isinstance(self.ds, dict):
                    self.logger.warning(
                        "r2e_tests missing in image; attempting recovery from ds.dockerfile (repo=%s)",
                        self.repo_name,
                    )
                    dockerfile_text = self.ds.get("dockerfile")
                    if isinstance(dockerfile_text, str) and dockerfile_text:
                        m = re.search(r"b64\s*=\s*'([A-Za-z0-9+/=]+)'", dockerfile_text)
                        if not m:
                            m = re.search(r'b64\s*=\s*\"([A-Za-z0-9+/=]+)\"', dockerfile_text)
                        if not m:
                            self.logger.error(
                                "Could not locate embedded r2e_tests tar (`b64 = ...`) in ds.dockerfile (repo=%s)",
                                self.repo_name,
                            )
                        if m:
                            try:
                                tar_bytes = base64.b64decode(m.group(1))
                            except Exception:
                                tar_bytes = b""
                            if tar_bytes:
                                self.logger.info(
                                    "Recovered dockerfile r2e_tests tar bytes: %d",
                                    len(tar_bytes),
                                )
                                with tempfile.TemporaryDirectory(prefix="r2e_tests_df_") as td:
                                    src_root = os.path.join(td, "r2e_tests")
                                    os.makedirs(src_root, exist_ok=True)
                                    try:
                                        with tarfile.open(
                                            fileobj=io.BytesIO(tar_bytes), mode="r:*"
                                        ) as tf:
                                            for member in tf.getmembers():
                                                name = (member.name or "").lstrip("/")
                                                if not name:
                                                    continue
                                                if not (name == "r2e_tests" or name.startswith("r2e_tests/")):
                                                    continue
                                                # Safety: never extract links.
                                                if member.issym() or member.islnk():
                                                    continue
                                                parts = [p for p in name.split("/") if p]
                                                if any(p == ".." for p in parts):
                                                    continue
                                                tf.extract(member, path=td)
                                    except Exception as e:
                                        self.logger.error(
                                            f"Failed to unpack dockerfile r2e_tests tar (ignored): {repr(e)}"
                                        )

                                    # Remove any symlinks in extracted tests (defense-in-depth).
                                    try:
                                        for root, dirs, files in os.walk(src_root):
                                            for fn in files:
                                                p = os.path.join(root, fn)
                                                if os.path.islink(p):
                                                    try:
                                                        os.unlink(p)
                                                    except Exception:
                                                        pass
                                    except Exception:
                                        pass

                                    try:
                                        extracted_files = [
                                            p
                                            for p in os.listdir(src_root)
                                            if os.path.isfile(os.path.join(src_root, p))
                                        ]
                                    except Exception:
                                        extracted_files = []
                                    if not extracted_files:
                                        self.logger.error(
                                            "Recovered dockerfile tar but extracted no files under r2e_tests/ (repo=%s)",
                                            self.repo_name,
                                        )
                                    if extracted_files:
                                        self.logger.info(
                                            "Recovered r2e_tests entries from dockerfile: %s",
                                            ", ".join(sorted(extracted_files)[:10]),
                                        )

                                    if os.path.isdir(src_root) and os.listdir(src_root):
                                        # Write into alt_path and repo_root (prefer real dirs).
                                        for dest in (f"{self.alt_path}/r2e_tests", f"{self.repo_path}/r2e_tests"):
                                            try:
                                                self.run(
                                                    "bash -lc "
                                                    + shlex.quote(
                                                        "set -e\n"
                                                        f"if [ -L '{dest}' ]; then rm -f '{dest}' || true; fi\n"
                                                        f"mkdir -p '{dest}'\n"
                                                    ),
                                                    timeout=20,
                                                    workdir="/",
                                                )
                                                self.copy_to_container(src_root, dest)
                                                self.run(
                                                    f"rm -rf '{dest}/r2e_tests' 2>/dev/null || true",
                                                    timeout=20,
                                                    workdir="/",
                                                )
                                                self.run(
                                                    f"find '{dest}' -type l -exec rm -f {{}} + 2>/dev/null || true",
                                                    timeout=20,
                                                    workdir="/",
                                                )
                                            except Exception as e:
                                                self.logger.error(
                                                    "Failed to restore r2e_tests to %s (ignored): %r",
                                                    dest,
                                                    e,
                                                )
                                                continue
            except Exception as e:
                self.logger.error(
                    f"Failed to recover r2e_tests from dockerfile (ignored): {repr(e)}"
                )

            # setup venv
            # modify the repo path to a common path
            # self.run(f"cp -r {self.repo_path} /workspace")

            # Ensure a convenient virtualenv entrypoint under alt_path (idempotent).
            # Avoid writing `.venv` inside the repo to prevent polluting patches.
            self.run(
                "bash -lc "
                + shlex.quote(
                    "set -e\n"
                    f"mkdir -p '{self.alt_path}/.local/bin'\n"
                    "VENV=''\n"
                    f"if [ -d '{self.repo_path}/.venv' ]; then VENV='{self.repo_path}/.venv';\n"
                    "elif [ -d /env/.venv ]; then VENV='/env/.venv';\n"
                    "elif [ -d /root/.venv ]; then VENV='/root/.venv';\n"
                    "fi\n"
                    "if [ -n \"$VENV\" ]; then\n"
                    f"  ln -sfn \"$VENV\" '{self.alt_path}/.venv' || true\n"
                    f"  ln -sfn \"$VENV/bin/python\" '{self.alt_path}/.local/bin/python' || true\n"
                    f"  ln -sfn \"$VENV/bin/python\" '{self.alt_path}/.local/bin/python3' || true\n"
                    f"  if [ -d \"$VENV/bin\" ]; then find \"$VENV/bin\" -type f -executable -exec ln -sf {{}} '{self.alt_path}/.local/bin/' \\; || true; fi\n"
                    "\n"
                    # Compatibility shims: some images' run_tests.sh expect `.venv` and `r2e_tests`
                    # in the repo root. Create them as symlinks (best-effort) but rely on
                    # `get_patch()` to strip them from the final diff if untracked.
                    f"  if [ ! -e '{self.repo_path}/.venv' ] && [ ! -L '{self.repo_path}/.venv' ]; then ln -sfn \"$VENV\" '{self.repo_path}/.venv' || true; fi\n"
                    f"  if [ '{self.repo_path}' != '{self.alt_path}' ] && [ -d '{self.alt_path}/r2e_tests' ]; then\n"
                    f"    # Prefer a real directory under the repo root: symlinks break `..` path semantics.\n"
                    f"    if [ -L '{self.repo_path}/r2e_tests' ]; then rm -f '{self.repo_path}/r2e_tests' || true; fi\n"
                    f"    if [ ! -e '{self.repo_path}/r2e_tests' ]; then cp -a '{self.alt_path}/r2e_tests' '{self.repo_path}/r2e_tests' 2>/dev/null || ln -sfn '{self.alt_path}/r2e_tests' '{self.repo_path}/r2e_tests' || true; fi\n"
                    f"  fi\n"
                    "fi\n"
                ),
                timeout=30,
                workdir="/",
            )
            # print(self.run(f"ls -l {self.alt_path}/.local/bin"))

            # Ensure small, common runtime deps exist in the SAME python/venv we
            # will execute tools with (e.g., `file_editor` depends on chardet).
            #
            # This must run even when we skip the heavier "pip install -e ."
            # repo-install step (which can downgrade image-pinned deps).
            try:
                self.run(
                    "bash -lc "
                    + shlex.quote(
                        "set -e\n"
                        f"cd '{self.repo_path}'\n"
                        "PY=''\n"
                        "if [ -x '.venv/bin/python' ]; then PY='.venv/bin/python';\n"
                        "elif [ -x '/env/.venv/bin/python' ]; then PY='/env/.venv/bin/python';\n"
                        "elif [ -x '/root/.venv/bin/python' ]; then PY='/root/.venv/bin/python';\n"
                        "elif command -v python >/dev/null 2>&1; then PY='python';\n"
                        "fi\n"
                        "if [ -z \"$PY\" ]; then\n"
                        "  exit 0\n"
                        "fi\n"
                        "if ! \"$PY\" -c 'import chardet' >/dev/null 2>&1; then\n"
                        "  \"$PY\" -m pip install chardet\n"
                        "fi\n"
                    ),
                    timeout=300,
                    workdir="/",
                )
            except Exception as e:
                self.logger.error(f"Failed to ensure chardet (ignored): {repr(e)}")

            # Install the repo into the venv so runtime deps (and ideally test deps) are present.
            #
            # Quarter-env images intentionally only bake a shared toolchain (/env/.venv),
            # so running upstream tests can fail due to missing deps (e.g. PyYAML, ruamel.yaml,
            # pytest plugins). Always do this best-effort install for non-swebench/swsmith runs.
            #
            # Notes:
            # - Prefer installing extras like `.[test]` / `.[dev]` when available.
            # - Keep logs for failures (don't fully silence pip).
            # - Install chardet into the SAME python/venv we will run tests with.
            repo_install_enabled = False
            try:
                if isinstance(self.ds, dict):
                    repo_install_enabled = bool(
                        self.ds.get("repo_copy_on_start")
                        or self.ds.get("repo_clone_on_start")
                        or self.ds.get("repo_install_on_start")
                    )
            except Exception:
                repo_install_enabled = False

            env_repo_install = (os.environ.get("R2EGYM_REPO_INSTALL_ON_START") or "").strip()
            if env_repo_install:
                repo_install_enabled = env_repo_install.lower() not in (
                    "0",
                    "false",
                    "no",
                    "off",
                )

            repo_install_cmd = (
                "bash -lc "
                + shlex.quote(
                    "set -e\n"
                    f"if [ ! -d '{self.repo_path}' ]; then\n"
                    "  echo '[repo_install] repo_path missing; skipping' >&2\n"
                    "  exit 0\n"
                    "fi\n"
                    f"cd '{self.repo_path}'\n"
                    "PY=''\n"
                    "if [ -x '.venv/bin/python' ]; then PY='.venv/bin/python';\n"
                    "elif [ -x '/env/.venv/bin/python' ]; then PY='/env/.venv/bin/python';\n"
                    "elif [ -x '/root/.venv/bin/python' ]; then PY='/root/.venv/bin/python';\n"
                    "elif command -v python >/dev/null 2>&1; then PY='python';\n"
                    "fi\n"
                    "if [ -z \"$PY\" ]; then\n"
                    "  echo '[repo_install] no python found; skipping' >&2\n"
                    "  exit 0\n"
                    "fi\n"
                    "echo \"[repo_install] using python: $PY\" >&2\n"
                    "\n"
                    "is_pkg=0\n"
                    "if [ -f 'pyproject.toml' ] || [ -f 'setup.py' ] || [ -f 'setup.cfg' ]; then is_pkg=1; fi\n"
                    "if [ \"$is_pkg\" = '1' ]; then\n"
                    "  install_ok=0\n"
                    "  # Try common extras first (best-effort).\n"
                    "  for spec in \".[default,test]\" \".[default,tests]\" \".[default]\" \".[test]\" \".[tests]\" \".[dev]\" \".[develop]\"; do\n"
                    "    out=\"/tmp/r2egym_repo_install_${spec//[^A-Za-z0-9]/_}.out\"\n"
                    "    err=\"/tmp/r2egym_repo_install_${spec//[^A-Za-z0-9]/_}.err\"\n"
                    "    if \"$PY\" -m pip install -e \"$spec\" >\"$out\" 2>\"$err\"; then\n"
                    "      install_ok=1\n"
                    "      echo \"[repo_install] installed: -e $spec\" >&2\n"
                    "      rm -f \"$out\" \"$err\" || true\n"
                    "      break\n"
                    "    else\n"
                    "      echo \"[repo_install] failed: -e $spec\" >&2\n"
                    "      tail -n 80 \"$err\" >&2 || true\n"
                    "      tail -n 80 \"$out\" >&2 || true\n"
                    "    fi\n"
                    "  done\n"
                    "\n"
                    "  if [ \"$install_ok\" = '0' ]; then\n"
                    "    out='/tmp/r2egym_repo_install_editable.out'\n"
                    "    err='/tmp/r2egym_repo_install_editable.err'\n"
                    "    if \"$PY\" -m pip install -e . >\"$out\" 2>\"$err\"; then\n"
                    "      install_ok=1\n"
                    "      echo \"[repo_install] installed: -e .\" >&2\n"
                    "      rm -f \"$out\" \"$err\" || true\n"
                    "    else\n"
                    "      echo \"[repo_install] failed: -e .\" >&2\n"
                    "      tail -n 120 \"$err\" >&2 || true\n"
                    "      tail -n 120 \"$out\" >&2 || true\n"
                    "    fi\n"
                    "  fi\n"
                    "\n"
                    "  if [ \"$install_ok\" = '0' ]; then\n"
                    "    out='/tmp/r2egym_repo_install_wheel.out'\n"
                    "    err='/tmp/r2egym_repo_install_wheel.err'\n"
                    "    if \"$PY\" -m pip install . >\"$out\" 2>\"$err\"; then\n"
                    "      install_ok=1\n"
                    "      echo \"[repo_install] installed: .\" >&2\n"
                    "      rm -f \"$out\" \"$err\" || true\n"
                    "    else\n"
                    "      echo \"[repo_install] failed: pip install .\" >&2\n"
                    "      tail -n 160 \"$err\" >&2 || true\n"
                    "      tail -n 160 \"$out\" >&2 || true\n"
                    "    fi\n"
                    "  fi\n"
                    "  # Never hard-fail setup_env due to install issues.\n"
                    "fi\n"
                    "\n"
                    "# Ensure small, common runtime deps exist in the SAME venv.\n"
                    "ch_out='/tmp/r2egym_pip_chardet.out'\n"
                    "ch_err='/tmp/r2egym_pip_chardet.err'\n"
                    "if ! \"$PY\" -m pip install chardet >\"$ch_out\" 2>\"$ch_err\"; then\n"
                    "  echo '[repo_install] failed: pip install chardet' >&2\n"
                    "  tail -n 80 \"$ch_err\" >&2 || true\n"
                    "  tail -n 80 \"$ch_out\" >&2 || true\n"
                    "else\n"
                    "  rm -f \"$ch_out\" \"$ch_err\" || true\n"
                    "fi\n"
                )
            )

            if repo_install_enabled:
                self.logger.info(
                    "Installing repo into venv (best-effort): %s", self.repo_path
                )
                self.run(repo_install_cmd, timeout=900, workdir="/")
            else:
                self.logger.info(
                    "Skipping repo install into venv (image-managed env): %s",
                    self.repo_path,
                )

            # Ensure a usable test runner exists.
            #
            # Some images ship a Python interpreter but no pytest installed,
            # which causes both agents and our harness runner to fail with:
            # - `pytest: command not found` (Exit code 127), or
            # - `No module named pytest` when using `python -m pytest`.
            #
            # Keep this best-effort and never fail setup_env.
            try:
                self.run(
                    "bash -lc "
                    + shlex.quote(
                        "set -e\n"
                        f"cd '{self.repo_path}'\n"
                        "PY=''\n"
                        "if [ -x '.venv/bin/python' ]; then PY='.venv/bin/python';\n"
                        "elif [ -x '/env/.venv/bin/python' ]; then PY='/env/.venv/bin/python';\n"
                        "elif [ -x '/root/.venv/bin/python' ]; then PY='/root/.venv/bin/python';\n"
                        "elif command -v python >/dev/null 2>&1; then PY='python';\n"
                        "fi\n"
                        "if [ -z \"$PY\" ]; then\n"
                        "  exit 0\n"
                        "fi\n"
                        "\n"
                        "need_pytest=0\n"
                        "if ! \"$PY\" - <<'PY'\n"
                        "import importlib.util\n"
                        "raise SystemExit(0 if importlib.util.find_spec('pytest') else 1)\n"
                        "PY\n"
                        "then\n"
                        "  need_pytest=1\n"
                        "fi\n"
                        "if [ \"$need_pytest\" = '1' ]; then\n"
                        "  out='/tmp/r2egym_pip_pytest.out'\n"
                        "  err='/tmp/r2egym_pip_pytest.err'\n"
                        "  if ! \"$PY\" -m pip install pytest >\"$out\" 2>\"$err\"; then\n"
                        "    echo '[env_deps] failed: pip install pytest' >&2\n"
                        "    tail -n 80 \"$err\" >&2 || true\n"
                        "    tail -n 80 \"$out\" >&2 || true\n"
                        "  else\n"
                        "    rm -f \"$out\" \"$err\" || true\n"
                        "  fi\n"
                        "fi\n"
                    ),
                    timeout=900,
                    workdir="/",
                )
            except Exception as e:
                self.logger.error(f"Failed to ensure pytest is installed (ignored): {repr(e)}")

            # Optional: environment repair hooks (best-effort).
            #
            # Use-cases:
            # - Missing system deps in the image (e.g. `java` for Taurus).
            # - Pinning/overriding python deps for legacy codepaths.
            #
            # Controls:
            # - ds row keys: apt_packages_on_start, pip_packages_on_start, on_start_bash
            # - env vars:
            #   - R2EGYM_APT_PACKAGES_ON_START="pkg1,pkg2"
            #   - R2EGYM_PIP_PACKAGES_ON_START="pkg1==x,pkg2"
            #   - R2EGYM_ON_START_BASH="..."
            # - repo-scoped env JSON maps (preferred for targeted fixes):
            #   - R2EGYM_REPO_APT_PACKAGES_ON_START_JSON='{"Blazemeter_taurus":["openjdk-17-jre-headless"]}'
            #   - R2EGYM_REPO_PIP_PACKAGES_ON_START_JSON='{"Blazemeter_taurus":["PyYAML<6"]}'
            #   - R2EGYM_REPO_ON_START_BASH_JSON='{"Blazemeter_taurus":"..."}'
            apt_pkgs = _get_repo_scoped_list(
                ds_key="apt_packages_on_start",
                env_key="R2EGYM_APT_PACKAGES_ON_START",
                env_repo_map_key="R2EGYM_REPO_APT_PACKAGES_ON_START_JSON",
            )
            pip_pkgs = _get_repo_scoped_list(
                ds_key="pip_packages_on_start",
                env_key="R2EGYM_PIP_PACKAGES_ON_START",
                env_repo_map_key="R2EGYM_REPO_PIP_PACKAGES_ON_START_JSON",
            )
            start_bash = _get_repo_scoped_bash(
                ds_key="on_start_bash",
                env_key="R2EGYM_ON_START_BASH",
                env_repo_map_key="R2EGYM_REPO_ON_START_BASH_JSON",
            )

            if apt_pkgs:
                pkgs = " ".join(shlex.quote(p) for p in apt_pkgs)
                self.logger.info("[env_fixup] installing apt packages: %s", ", ".join(apt_pkgs))
                self.run(
                    "bash -lc "
                    + shlex.quote(
                        "set -e\n"
                        "if command -v apt-get >/dev/null 2>&1; then\n"
                        "  export DEBIAN_FRONTEND=noninteractive\n"
                        "  apt-get update\n"
                        f"  apt-get install -y --no-install-recommends {pkgs}\n"
                        "else\n"
                        "  echo '[env_fixup] apt-get not found; skipping' >&2\n"
                        "fi\n"
                    ),
                    timeout=1200,
                    workdir="/",
                )

            if pip_pkgs:
                specs = " ".join(shlex.quote(p) for p in pip_pkgs)
                self.logger.info("[env_fixup] installing pip packages: %s", ", ".join(pip_pkgs))
                self.run(
                    "bash -lc "
                    + shlex.quote(
                        "set -e\n"
                        f"cd '{self.repo_path}'\n"
                        "PY=''\n"
                        "if [ -x '.venv/bin/python' ]; then PY='.venv/bin/python';\n"
                        "elif [ -x '/env/.venv/bin/python' ]; then PY='/env/.venv/bin/python';\n"
                        "elif [ -x '/root/.venv/bin/python' ]; then PY='/root/.venv/bin/python';\n"
                        "elif command -v python >/dev/null 2>&1; then PY='python';\n"
                        "fi\n"
                        "if [ -z \"$PY\" ]; then\n"
                        "  echo '[env_fixup] no python found; skipping pip installs' >&2\n"
                        "  exit 0\n"
                        "fi\n"
                        f"\"$PY\" -m pip install {specs}\n"
                    ),
                    timeout=1200,
                    workdir="/",
                )

            if start_bash:
                self.logger.info("[env_fixup] running on-start bash for repo=%s", self.repo_name)
                self.run(
                    "bash -lc " + shlex.quote(start_bash),
                    timeout=1200,
                    workdir="/",
                )

            # self.run(f"mv {self.repo_path} /workspace")
            # self.repo_path = "/workspace"

            # install required packages
            # self.run("uv pip install tree_sitter_languages") # remove since already installed in new dockers

            self.run("find . -name '*.pyc' -delete")

            self.run("find . -name '__pycache__' -exec rm -rf {} +")

            # also delete pycache and pyc from /r2e_tests (best-effort; quarter-env
            # runs may not have this path at all)
            self.run("if [ -d /r2e_tests ]; then find /r2e_tests -name '*.pyc' -delete; fi", workdir="/")
            self.run(
                "if [ -d /r2e_tests ]; then find /r2e_tests -name '__pycache__' -exec rm -rf {} +; fi",
                workdir="/",
            )

            # move all skip files (if present) to /root
            for skip_file in SKIP_FILES_NEW:
                self.run(
                    f"mv {self.repo_path}/{skip_file} {self.alt_path}/{skip_file} 2>/dev/null || true"
                )

            # Some images place r2e_tests at /r2e_tests (legacy).
            self.run(
                f"if [ -d /r2e_tests ] && [ ! -e {self.alt_path}/r2e_tests ]; then mv /r2e_tests {self.alt_path}/r2e_tests; fi",
                workdir="/",
            )

            # Ensure tests are available under the repo root (paths derived from
            # __file__/inspect() resolve into the repo).
            #
            # Prefer a real directory over a symlink: a symlinked `r2e_tests` can
            # break `..` path semantics for tests that do `dirname(__file__) + '/../x'`.
            self.run(
                "bash -lc "
                + shlex.quote(
                    f"if [ '{self.repo_path}' != '{self.alt_path}' ] && [ -d '{self.alt_path}/r2e_tests' ]; then\n"
                    f"  if [ -L '{self.repo_path}/r2e_tests' ]; then rm -f '{self.repo_path}/r2e_tests' || true; fi\n"
                    f"  if [ ! -e '{self.repo_path}/r2e_tests' ]; then cp -a '{self.alt_path}/r2e_tests' '{self.repo_path}/r2e_tests' 2>/dev/null || ln -sfn '{self.alt_path}/r2e_tests' '{self.repo_path}/r2e_tests' || true; fi\n"
                    "fi\n"
                ),
                timeout=10,
                workdir="/",
            )

            # Ensure global Python shims exist before creating resource aliases.
            # Some shims (e.g. sitecustomize) prevent stdlib shadowing when we
            # create repo-root resource directories like `json/`.
            self._ensure_python_shims()

            # Ensure `mocker` fixture is available even when images don't ship
            # `pytest-mock` (common pipeline failure during collection).
            self._ensure_r2e_tests_conftest_shim()

            # Fix common resource-path assumptions for synthetic tests.
            self._ensure_repo_resource_shims()

            # Best-effort: reuse the per-image `MAP_B64` mapping (if present) from
            # the original runner shipped in the image.
            #
            # Many `lllqaq/*-final` images include a `run_tests.sh` that encodes a
            # mapping from synthetic `r2e_tests/test_*.py` files to their original
            # repo-relative locations. Running tests from their original location
            # helps preserve `__file__`-relative resource paths (fixes many
            # FileNotFoundError cases).
            map_b64 = ""
            try:
                runner_path = f"{self.alt_path}/run_tests.sh"
                out, _ = self.run(
                    "bash -lc "
                    + shlex.quote(
                        "set -e\n"
                        f"RT_SH={shlex.quote(runner_path)}\n"
                        "if [ ! -f \"$RT_SH\" ]; then exit 0; fi\n"
                        "python - <<'PY'\n"
                        "import os\n"
                        "import re\n"
                        "\n"
                        "p = os.environ.get('RT_SH') or ''\n"
                        "try:\n"
                        "    s = open(p, 'r', encoding='utf-8', errors='replace').read()\n"
                        "except Exception:\n"
                        "    raise SystemExit(0)\n"
                        "\n"
                        "m = re.search(r\"\\bMAP_B64\\s*=\\s*'([A-Za-z0-9+/=]+)'\", s)\n"
                        "if not m:\n"
                        "    m = re.search(r\"\\bMAP_B64\\s*=\\s*\\\"([A-Za-z0-9+/=]+)\\\"\", s)\n"
                        "if not m:\n"
                        "    m = re.search(r\"export\\s+MAP_B64\\s*=\\s*'([A-Za-z0-9+/=]+)'\", s)\n"
                        "if not m:\n"
                        "    m = re.search(r\"export\\s+MAP_B64\\s*=\\s*\\\"([A-Za-z0-9+/=]+)\\\"\", s)\n"
                        "if m:\n"
                        "    print(m.group(1))\n"
                        "PY\n"
                    ),
                    timeout=10,
                    workdir="/",
                )
                map_b64 = (out or "").strip()
            except Exception:
                map_b64 = ""

            # Always write a harness-managed /run_tests.sh:
            # - run from the repo root,
            # - execute synthetic tests under `<repo>/r2e_tests` (R2E-Gym style),
            # - avoid copying tests into "original paths" based on metadata.
            self.run(
                "bash -lc "
                + shlex.quote(
                    "cat > /run_tests.sh <<'EOF'\n"
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "\n"
                    f"cd '{self.repo_path}'\n"
                    "export REPO_ROOT=\"$PWD\"\n"
                    f"export R2EGYM_REPO_NAME={shlex.quote(str(self.repo_name))}\n"
                    "\n"
                    "PY=\".venv/bin/python\"\n"
                    "if [ -x \"$PY\" ]; then\n"
                    "  :\n"
                    "elif [ -x \"/env/.venv/bin/python\" ]; then\n"
                    "  PY=\"/env/.venv/bin/python\"\n"
                    "elif [ -x \"/root/.venv/bin/python\" ]; then\n"
                    "  PY=\"/root/.venv/bin/python\"\n"
                    "elif command -v python >/dev/null 2>&1; then\n"
                    "  PY=\"python\"\n"
                    "else\n"
                    "  echo \"No python interpreter found\" >&2\n"
                    "  exit 127\n"
                    "fi\n"
                    "\n"
                    "export PATH=\"$(dirname \"$PY\"):$PATH\"\n"
                    "\n"
                    "# Some older dependencies still import the removed stdlib `symbol` module\n"
                    "# on Python 3.11+. Provide a shim on PYTHONPATH so subprocesses / isolated\n"
                    "# environments (e.g., PEX) can also import it.\n"
                    "SHIMS_DIR=\"/tmp/r2egym_shims\"\n"
                    "mkdir -p \"$SHIMS_DIR\" 2>/dev/null || true\n"
                    "if [ ! -f \"$SHIMS_DIR/symbol.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/symbol.py\" <<'PY'\n"
                    "# Auto-generated shim for Python 3.11+ (stdlib symbol module removed)\n"
                    "from lib2to3.pygram import python_symbols as _py_syms\n"
                    "for _n in dir(_py_syms):\n"
                    "    if not _n.startswith('_'):\n"
                    "        globals()[_n] = getattr(_py_syms, _n)\n"
                    "sym_name = {getattr(_py_syms, _n): _n for _n in dir(_py_syms) if not _n.startswith('_')}\n"
                    "PY\n"
                    "fi\n"
                    "\n"
                    "# keylime imports `gpg` for PGP signature verification. Some images ship\n"
                    "# a Python runtime that lacks a usable `gpg` module, which breaks imports\n"
                    "# even when tests don't exercise the PGP codepath. Provide a lightweight\n"
                    "# shim that uses the `gpg` binary.\n"
                    "if [ \"$R2EGYM_REPO_NAME\" = 'keylime_keylime' ] && [ ! -f \"$SHIMS_DIR/gpg.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/gpg.py\" <<'PY'\n"
                    "from __future__ import annotations\n"
                    "\n"
                    "import os\n"
                    "import subprocess\n"
                    "import tempfile\n"
                    "from dataclasses import dataclass\n"
                    "from typing import Optional, Tuple\n"
                    "\n"
                    "\n"
                    "@dataclass\n"
                    "class _Sig:\n"
                    "    status: int\n"
                    "\n"
                    "\n"
                    "@dataclass\n"
                    "class _VerifyResult:\n"
                    "    signatures: list[_Sig]\n"
                    "\n"
                    "\n"
                    "@dataclass\n"
                    "class _ImportResult:\n"
                    "    considered: list[str]\n"
                    "\n"
                    "\n"
                    "class Context:\n"
                    "    def __init__(self, home_dir: Optional[str] = None, **kwargs):\n"
                    "        self.home_dir = home_dir\n"
                    "\n"
                    "    def key_import(self, key: bytes) -> _ImportResult:\n"
                    "        home = self.home_dir or tempfile.mkdtemp(prefix='gpg_home_')\n"
                    "        os.makedirs(home, exist_ok=True)\n"
                    "        cmd = ['gpg', '--batch', '--yes', '--homedir', home, '--import']\n"
                    "        p = subprocess.run(cmd, input=key, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                    "        if p.returncode != 0:\n"
                    "            raise RuntimeError(p.stderr.decode('utf-8', errors='replace'))\n"
                    "        return _ImportResult(considered=['ok'])\n"
                    "\n"
                    "    def verify(self, data: bytes, sig: bytes) -> Tuple[None, _VerifyResult]:\n"
                    "        home = self.home_dir or tempfile.mkdtemp(prefix='gpg_home_')\n"
                    "        os.makedirs(home, exist_ok=True)\n"
                    "        with tempfile.NamedTemporaryFile('wb', delete=False) as f_data:\n"
                    "            f_data.write(data)\n"
                    "            data_path = f_data.name\n"
                    "        with tempfile.NamedTemporaryFile('wb', delete=False) as f_sig:\n"
                    "            f_sig.write(sig)\n"
                    "            sig_path = f_sig.name\n"
                    "        try:\n"
                    "            cmd = ['gpg', '--batch', '--homedir', home, '--verify', sig_path, data_path]\n"
                    "            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                    "            status = 0 if p.returncode == 0 else int(p.returncode or 1)\n"
                    "            return None, _VerifyResult(signatures=[_Sig(status=status)])\n"
                    "        finally:\n"
                    "            try:\n"
                    "                os.unlink(data_path)\n"
                    "            except Exception:\n"
                    "                pass\n"
                    "            try:\n"
                    "                os.unlink(sig_path)\n"
                    "            except Exception:\n"
                    "                pass\n"
                    "PY\n"
                    "fi\n"
                    "\n"
                    "# Minimal pytest shim plugin: some repos' conftest expect custom options\n"
                    "# (e.g. pymedphys expects --pylint) even when third-party plugins are not\n"
                    "# auto-loaded.\n"
                    "if [ ! -f \"$SHIMS_DIR/r2egym_pytest_shims.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/r2egym_pytest_shims.py\" <<'PY'\n"
                    "def pytest_addoption(parser):\n"
                    "    # Best-effort: avoid crashing if the option already exists.\n"
                    "    try:\n"
                    "        parser.addoption(\n"
                    "            \"--pylint\",\n"
                    "            action=\"store_true\",\n"
                    "            default=False,\n"
                    "            help=\"(r2egym shim) present for repos whose conftest calls getoption('--pylint')\",\n"
                    "        )\n"
                    "    except Exception:\n"
                    "        pass\n"
                    "PY\n"
                    "fi\n"
                    "\n"
                    "# Pin stdlib `json` even when the repo has a top-level `json/` resource dir.\n"
                    "if [ ! -f \"$SHIMS_DIR/sitecustomize.py\" ]; then\n"
                    "  cat > \"$SHIMS_DIR/sitecustomize.py\" <<'PY'\n"
                    "from __future__ import annotations\n"
                    "\n"
                    "import os\n"
                    "import sys\n"
                    "\n"
                    "def _real(p: str) -> str:\n"
                    "    try:\n"
                    "        return os.path.realpath(p)\n"
                    "    except Exception:\n"
                    "        return p\n"
                    "\n"
                    "repo_root = (os.environ.get('REPO_ROOT') or '').strip()\n"
                    "repo_root = _real(repo_root) if repo_root else ''\n"
                    "orig = list(sys.path)\n"
                    "try:\n"
                    "    sys.path[:] = [\n"
                    "        p\n"
                    "        for p in sys.path\n"
                    "        if p not in ('', '.') and (not repo_root or _real(p) != repo_root)\n"
                    "    ]\n"
                    "    import json as _stdlib_json  # noqa: F401\n"
                    "finally:\n"
                    "    sys.path[:] = orig\n"
                    "PY\n"
                    "fi\n"
                    "export PYTHONPATH=\"$SHIMS_DIR:$REPO_ROOT:${PYTHONPATH:-}\"\n"
                    "\n"
                    "export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1\n"
                    "export HOME=/tmp\n"
                    "export TMPDIR=/tmp\n"
                    "mkdir -p \"$HOME\" \"$TMPDIR\" 2>/dev/null || true\n"
                    "\n"
                    "export PYTHONWARNINGS='ignore::UserWarning,ignore::SyntaxWarning'\n"
                    "\n"
                    "TESTS_DIR=\"$REPO_ROOT/r2e_tests\"\n"
                    f"export MAP_B64='{map_b64}'\n"
                    f"export TEST_NAMES_B64='{test_names_b64}'\n"
                    f"export TEST_PATCH_PATHS_B64='{test_patch_paths_b64}'\n"
                    "\n"
                    "if [ ! -d \"$TESTS_DIR\" ]; then\n"
                    "  set +e\n"
                    "  \"$PY\" - <<'PY'\n"
                    "import base64\n"
                    "import json\n"
                    "import os\n"
                    "from pathlib import Path\n"
                    "\n"
                    "repo = Path(os.environ.get('REPO_ROOT', '.')).resolve()\n"
                    "\n"
                    "def _b64_json(var: str):\n"
                    "    b = os.environ.get(var, '')\n"
                    "    if not b:\n"
                    "        return None\n"
                    "    try:\n"
                    "        return json.loads(base64.b64decode(b).decode('utf-8'))\n"
                    "    except Exception:\n"
                    "        return None\n"
                    "\n"
                    "paths = []\n"
                    "raw = _b64_json('TEST_PATCH_PATHS_B64') or []\n"
                    "if isinstance(raw, list):\n"
                    "    for p in raw:\n"
                    "        if not isinstance(p, str) or not p:\n"
                    "            continue\n"
                    "        rel = p.strip().lstrip('./')\n"
                    "        if not rel or rel.startswith('/') or rel.startswith('..'):\n"
                    "            continue\n"
                    "        if (repo / rel).is_file():\n"
                    "            paths.append(rel)\n"
                    "\n"
                    "if not paths:\n"
                    "    if (repo / 'tests').is_dir():\n"
                    "        paths = ['tests']\n"
                    "    elif (repo / 'test').is_dir():\n"
                    "        paths = ['test']\n"
                    "    else:\n"
                    "        paths = ['.']\n"
                    "\n"
                    "pytest_args = [\n"
                    "    '-rA',\n"
                    "    '--import-mode=prepend',\n"
                    "    '-c', '/dev/null',\n"
                    "    '-o', 'python_classes=Test* test*',\n"
                    "    '--confcutdir=.',\n"
                    "    '--rootdir=.',\n"
                    "    '-W', 'ignore',\n"
                    "    '-p', 'no:localstack.testing.pytest.snapshot',\n"
                    "    '-p', 'no:pytest_pylint',\n"
                    "]\n"
                    "repo_name = (os.environ.get('R2EGYM_REPO_NAME') or '').strip()\n"
                    "if repo_name in ('sphinx-doc_sphinx', 'sphinx_doc_sphinx'):\n"
                    "    pytest_args += ['-p', 'sphinx.testing.fixtures']\n"
                    "if repo_name in ('da4089_simplefix',):\n"
                    "    pytest_args += ['-o', 'addopts=']\n"
                    "if repo_name in ('localstack', 'localstack_localstack'):\n"
                    "    pytest_args += [\n"
                    "        '-p', 'no:localstack.testing.pytest.marking',\n"
                    "        '-p', 'no:localstack.testing.pytest.detect_thread_leakage',\n"
                    "    ]\n"
                    "\n"
                    "# Make conftest `config.getoption()` tolerant to unknown options.\n"
                    "try:\n"
                    "    from _pytest.config import Config as _PytestConfig\n"
                    "    _orig_getoption = _PytestConfig.getoption\n"
                    "    def _safe_getoption(self, name, default=None, skip=False):\n"
                    "        try:\n"
                    "            return _orig_getoption(self, name, default=default, skip=skip)\n"
                    "        except Exception:\n"
                    "            return default\n"
                    "    _PytestConfig.getoption = _safe_getoption\n"
                    "except Exception:\n"
                    "    pass\n"
                    "\n"
                    "import pytest\n"
                    "raise SystemExit(pytest.main([*pytest_args, *paths]))\n"
                    "PY\n"
                    "  RC=$?\n"
                    "  set -e\n"
                    "  exit \"$RC\"\n"
                    "fi\n"
                    "\n"
                    "# Guard against duplicated collection caused by a nested\n"
                    "# r2e_tests directory or symlink loop (e.g. r2e_tests/r2e_tests -> r2e_tests).\n"
                    "rm -rf \"$TESTS_DIR/r2e_tests\" 2>/dev/null || true\n"
                    "\n"
                    "RC=0\n"
                    "if [ -n \"$MAP_B64\" ]; then\n"
                    "  set +e\n"
                    "  \"$PY\" - <<'PY'\n"
                    "import os, sys\n"
                    "\n"
                    "orig_sys_path = list(sys.path)\n"
                    "\n"
                    "# Avoid stdlib shadowing by repo-local modules (e.g. json.py).\n"
                    "repo_root = os.path.realpath(os.environ.get('REPO_ROOT') or os.getcwd())\n"
                    "def _real(p: str) -> str:\n"
                    "    try:\n"
                    "        return os.path.realpath(p)\n"
                    "    except Exception:\n"
                    "        return p\n"
                    "sys.path[:] = [p for p in sys.path if p not in ('', '.') and _real(p) != repo_root]\n"
                    "\n"
                    "import base64, json, shutil, re\n"
                    "from pathlib import Path\n"
                    "\n"
                    "# Restore sys.path so tests can import project modules.\n"
                    "sys.path[:] = orig_sys_path\n"
                    "\n"
                    "repo = Path(os.environ.get('REPO_ROOT', '.')).resolve()\n"
                    "tests_dir = repo / 'r2e_tests'\n"
                    "\n"
                    "def _b64_json(var: str):\n"
                    "    b = os.environ.get(var, '')\n"
                    "    if not b:\n"
                    "        return None\n"
                    "    try:\n"
                    "        return json.loads(base64.b64decode(b).decode('utf-8'))\n"
                    "    except Exception:\n"
                    "        return None\n"
                    "\n"
                    "def _is_skippable_name(name: str) -> bool:\n"
                    "    base = name.rsplit('/', 1)[-1].lower()\n"
                    "    return base in ('conftest.py', '__init__.py')\n"
                    "\n"
                    "mp = _b64_json('MAP_B64') or {}\n"
                    "names = mp.get('names') or []\n"
                    "paths = mp.get('paths') or []\n"
                    "\n"
                    "copied = []\n"
                    "run_paths = []\n"
                    "\n"
                    "def _looks_like_test(py_src: str) -> bool:\n"
                    "    if not isinstance(py_src, str) or not py_src:\n"
                    "        return False\n"
                    "    # Covers pytest-style test functions and unittest-style test methods.\n"
                    "    return bool(re.search(r'(?m)^\\\\s*def\\\\s+test_', py_src))\n"
                    "\n"
                    "try:\n"
                    "    if (\n"
                    "        isinstance(names, list)\n"
                    "        and isinstance(paths, list)\n"
                    "        and names\n"
                    "        and len(names) == len(paths)\n"
                    "    ):\n"
                    "        # New datasets: copy r2e_tests/<name> -> <repo>/<rel> (overwrite) so that\n"
                    "        # __file__/inspect()-relative resource paths and intra-test imports work.\n"
                    "        for name, rel in zip(names, paths):\n"
                    "            if not isinstance(name, str) or not isinstance(rel, str) or not name or not rel:\n"
                    "                continue\n"
                    "            src = tests_dir / name\n"
                    "            if not src.is_file():\n"
                    "                continue\n"
                    "            dst = repo / rel\n"
                    "            try:\n"
                    "                dst.parent.mkdir(parents=True, exist_ok=True)\n"
                    "            except Exception:\n"
                    "                pass\n"
                    "            try:\n"
                    "                shutil.copyfile(src, dst)\n"
                    "                copied.append(rel)\n"
                    "            except Exception:\n"
                    "                continue\n"
                    "            if _is_skippable_name(rel):\n"
                    "                continue\n"
                    "            try:\n"
                    "                py_src = src.read_text(encoding='utf-8', errors='replace')\n"
                    "            except Exception:\n"
                    "                py_src = ''\n"
                    "            if _looks_like_test(py_src):\n"
                    "                run_paths.append(rel)\n"
                    "    elif isinstance(paths, list) and paths:\n"
                    "        # Legacy datasets: run pytest directly on repo-relative paths.\n"
                    "        for rel in paths:\n"
                    "            if not isinstance(rel, str) or not rel:\n"
                    "                continue\n"
                    "            p = repo / rel\n"
                    "            if not p.exists() or not p.is_file():\n"
                    "                continue\n"
                    "            if _is_skippable_name(rel):\n"
                    "                continue\n"
                    "            try:\n"
                    "                py_src = p.read_text(encoding='utf-8', errors='replace')\n"
                    "            except Exception:\n"
                    "                py_src = ''\n"
                    "            if _looks_like_test(py_src):\n"
                    "                run_paths.append(rel)\n"
                    "except Exception:\n"
                    "    run_paths = []\n"
                    "\n"
                    "if not run_paths:\n"
                    "    # Fallback: explicitly run synthetic tests from r2e_tests.\n"
                    "    test_names = _b64_json('TEST_NAMES_B64') or []\n"
                    "    if isinstance(test_names, list):\n"
                    "        for name in test_names:\n"
                    "            if not isinstance(name, str) or not name:\n"
                    "                continue\n"
                    "            if _is_skippable_name(name):\n"
                    "                continue\n"
                    "            p = tests_dir / name\n"
                    "            if p.is_file():\n"
                    "                try:\n"
                    "                    run_paths.append(p.relative_to(repo).as_posix())\n"
                    "                except Exception:\n"
                    "                    run_paths.append(p.as_posix())\n"
                    "\n"
                    "if not run_paths:\n"
                    "    run_paths = ['r2e_tests']\n"
                    "\n"
                    "# Ensure a `symbol` shim exists in site-packages for subprocesses that ignore\n"
                    "# PYTHONPATH (e.g., PEX isolation).\n"
                    "try:\n"
                    "    import site\n"
                    "    sp = None\n"
                    "    for d in (site.getsitepackages() or []):\n"
                    "        if isinstance(d, str) and d.endswith('site-packages'):\n"
                    "            sp = d\n"
                    "            break\n"
                    "    if sp is None:\n"
                    "        sps = site.getsitepackages() or []\n"
                    "        sp = sps[0] if sps else None\n"
                    "    if sp:\n"
                    "        sym_path = Path(sp) / 'symbol.py'\n"
                    "        if not sym_path.exists():\n"
                    "            sym_lines = [\n"
                    "                '# Auto-generated shim for Python 3.11+ (stdlib symbol module removed)',\n"
                    "                'from lib2to3.pygram import python_symbols as _py_syms',\n"
                    "                'for _n in dir(_py_syms):',\n"
                    "                \"    if not _n.startswith('_'):\",\n"
                    "                '        globals()[_n] = getattr(_py_syms, _n)',\n"
                    "                \"sym_name = {getattr(_py_syms, _n): _n for _n in dir(_py_syms) if not _n.startswith('_')}\",\n"
                    "                '',\n"
                    "            ]\n"
                    "            sym_path.write_text(\"\\n\".join(sym_lines) + \"\\n\", encoding='utf-8')\n"
                    "except Exception:\n"
                    "    pass\n"
                    "\n"
                    "confcutdir = 'r2e_tests'\n"
                    "for p in run_paths:\n"
                    "    if isinstance(p, str) and not p.startswith('r2e_tests'):\n"
                    "        confcutdir = '.'\n"
                    "        break\n"
                    "\n"
                    "pytest_args = [\n"
                    "    '-rA',\n"
                    "    '--import-mode=prepend',\n"
                    "    '-c', '/dev/null',\n"
                    "    '-o', 'python_classes=Test* test*',\n"
                    "    f'--confcutdir={confcutdir}',\n"
                    "    '--rootdir=.',\n"
                    "    '-W', 'ignore',\n"
                    "    '-p', 'no:localstack.testing.pytest.snapshot',\n"
                    "    '-p', 'no:pytest_pylint',\n"
                    "]\n"
                    "repo_name = (os.environ.get('R2EGYM_REPO_NAME') or '').strip()\n"
                    "if repo_name in ('sphinx-doc_sphinx', 'sphinx_doc_sphinx'):\n"
                    "    pytest_args += ['-p', 'sphinx.testing.fixtures']\n"
                    "if repo_name in ('da4089_simplefix',):\n"
                    "    pytest_args += ['-o', 'addopts=']\n"
                    "if repo_name in ('localstack', 'localstack_localstack'):\n"
                    "    # Localstack enforces aws_* markers for tests under tests/aws/ and can\n"
                    "    # abort the run for synthetic tests that don't carry those markers.\n"
                    "    pytest_args += [\n"
                    "        '-p', 'no:localstack.testing.pytest.marking',\n"
                    "        '-p', 'no:localstack.testing.pytest.detect_thread_leakage',\n"
                    "    ]\n"
                    "\n"
                    "rc = 1\n"
                    "try:\n"
                    "    # Make conftest `config.getoption()` tolerant to unknown options.\n"
                    "    try:\n"
                    "        from _pytest.config import Config as _PytestConfig\n"
                    "        _orig_getoption = _PytestConfig.getoption\n"
                    "        def _safe_getoption(self, name, default=None, skip=False):\n"
                    "            try:\n"
                    "                return _orig_getoption(self, name, default=default, skip=skip)\n"
                    "            except Exception:\n"
                    "                return default\n"
                    "        _PytestConfig.getoption = _safe_getoption\n"
                    "    except Exception:\n"
                    "        pass\n"
                    "\n"
                    "    import pytest\n"
                    "    rc = pytest.main([*pytest_args, *run_paths])\n"
                    "    # Pytest exit code 5: no tests collected.\n"
                    "    if rc == 5 and run_paths != ['r2e_tests']:\n"
                    "        rc = pytest.main([*pytest_args, 'r2e_tests'])\n"
                    "finally:\n"
                    "    # Restore overwritten files to baseline to avoid polluting output_patch.\n"
                    "    import subprocess\n"
                    "    def _is_tracked(p: str) -> bool:\n"
                    "        try:\n"
                    "            subprocess.run(\n"
                    "                ['git', '-C', repo.as_posix(), 'ls-files', '--error-unmatch', p],\n"
                    "                stdout=subprocess.DEVNULL,\n"
                    "                stderr=subprocess.DEVNULL,\n"
                    "                check=True,\n"
                    "            )\n"
                    "            return True\n"
                    "        except Exception:\n"
                    "            return False\n"
                    "    for rel in copied:\n"
                    "        if not isinstance(rel, str) or not rel:\n"
                    "            continue\n"
                    "        if _is_tracked(rel):\n"
                    "            subprocess.run(\n"
                    "                ['git', '-C', repo.as_posix(), 'checkout', '--', rel],\n"
                    "                stdout=subprocess.DEVNULL,\n"
                    "                stderr=subprocess.DEVNULL,\n"
                    "            )\n"
                    "        else:\n"
                    "            try:\n"
                    "                (repo / rel).unlink(missing_ok=True)\n"
                    "            except Exception:\n"
                    "                pass\n"
                    "\n"
                    "raise SystemExit(rc)\n"
                    "PY\n"
                    "  RC=$?\n"
                    "  set -e\n"
                    "else\n"
                    "  set +e\n"
                    "  \"$PY\" - <<'PY'\n"
                    "import os, sys\n"
                    "\n"
                    "orig_sys_path = list(sys.path)\n"
                    "\n"
                    "# Avoid stdlib shadowing by repo-local modules (e.g. json.py).\n"
                    "repo_root = os.path.realpath(os.environ.get('REPO_ROOT') or os.getcwd())\n"
                    "def _real(p: str) -> str:\n"
                    "    try:\n"
                    "        return os.path.realpath(p)\n"
                    "    except Exception:\n"
                    "        return p\n"
                    "sys.path[:] = [p for p in sys.path if p not in ('', '.') and _real(p) != repo_root]\n"
                    "\n"
                    "import base64, json\n"
                    "sys.path[:] = orig_sys_path\n"
                    "from pathlib import Path\n"
                    "\n"
                    "repo = Path(os.environ.get('REPO_ROOT', '.')).resolve()\n"
                    "tests_dir = repo / 'r2e_tests'\n"
                    "paths = []\n"
                    "b = os.environ.get('TEST_NAMES_B64', '')\n"
                    "names = []\n"
                    "if b:\n"
                    "    try:\n"
                    "        names = json.loads(base64.b64decode(b).decode('utf-8'))\n"
                    "    except Exception:\n"
                    "        names = []\n"
                    "for name in names:\n"
                    "    if not isinstance(name, str) or not name:\n"
                    "        continue\n"
                    "    base = name.rsplit('/', 1)[-1].lower()\n"
                    "    if base == 'conftest.py' or base == '__init__.py':\n"
                    "        continue\n"
                    "    p = tests_dir / name\n"
                    "    if p.is_file():\n"
                    "        paths.append(p.as_posix())\n"
                    "if not paths:\n"
                    "    paths = ['r2e_tests']\n"
                    "\n"
                    "# Ensure a `symbol` shim exists in site-packages for subprocesses that ignore\n"
                    "# PYTHONPATH (e.g., PEX isolation).\n"
                    "try:\n"
                    "    import site\n"
                    "    sp = None\n"
                    "    for d in (site.getsitepackages() or []):\n"
                    "        if isinstance(d, str) and d.endswith('site-packages'):\n"
                    "            sp = d\n"
                    "            break\n"
                    "    if sp is None:\n"
                    "        sps = site.getsitepackages() or []\n"
                    "        sp = sps[0] if sps else None\n"
                    "    if sp:\n"
                    "        sym_path = Path(sp) / 'symbol.py'\n"
                    "        if not sym_path.exists():\n"
                    "            sym_lines = [\n"
                    "                '# Auto-generated shim for Python 3.11+ (stdlib symbol module removed)',\n"
                    "                'from lib2to3.pygram import python_symbols as _py_syms',\n"
                    "                'for _n in dir(_py_syms):',\n"
                    "                \"    if not _n.startswith('_'):\",\n"
                    "                '        globals()[_n] = getattr(_py_syms, _n)',\n"
                    "                \"sym_name = {getattr(_py_syms, _n): _n for _n in dir(_py_syms) if not _n.startswith('_')}\",\n"
                    "                '',\n"
                    "            ]\n"
                    "            sym_path.write_text(\"\\n\".join(sym_lines) + \"\\n\", encoding='utf-8')\n"
                    "except Exception:\n"
                    "    pass\n"
                    "# Run pytest in-process so stdlib modules stay pinned.\n"
                    "import pytest\n"
                    "pytest_args = [\n"
                    "    '-rA',\n"
                    "    '--import-mode=prepend',\n"
                    "    '-c', '/dev/null',\n"
                    "    '-o', 'python_classes=Test* test*',\n"
                    "    '--confcutdir=r2e_tests',\n"
                    "    '--rootdir=.',\n"
                    "    '-W', 'ignore',\n"
                    "    '-p', 'no:localstack.testing.pytest.snapshot',\n"
                    "    '-p', 'no:pytest_pylint',\n"
                    "]\n"
                    "repo_name = (os.environ.get('R2EGYM_REPO_NAME') or '').strip()\n"
                    "if repo_name in ('sphinx-doc_sphinx', 'sphinx_doc_sphinx'):\n"
                    "    pytest_args += ['-p', 'sphinx.testing.fixtures']\n"
                    "if repo_name in ('da4089_simplefix',):\n"
                    "    pytest_args += ['-o', 'addopts=']\n"
                    "if repo_name in ('localstack', 'localstack_localstack'):\n"
                    "    pytest_args += [\n"
                    "        '-p', 'no:localstack.testing.pytest.marking',\n"
                    "        '-p', 'no:localstack.testing.pytest.detect_thread_leakage',\n"
                    "    ]\n"
                    "# Make conftest `config.getoption()` tolerant to unknown options.\n"
                    "try:\n"
                    "    from _pytest.config import Config as _PytestConfig\n"
                    "    _orig_getoption = _PytestConfig.getoption\n"
                    "    def _safe_getoption(self, name, default=None, skip=False):\n"
                    "        try:\n"
                    "            return _orig_getoption(self, name, default=default, skip=skip)\n"
                    "        except Exception:\n"
                    "            return default\n"
                    "    _PytestConfig.getoption = _safe_getoption\n"
                    "except Exception:\n"
                    "    pass\n"
                    "rc = pytest.main([*pytest_args, *paths])\n"
                    "if rc == 5 and paths != ['r2e_tests']:\n"
                    "    rc = pytest.main([*pytest_args, 'r2e_tests'])\n"
                    "raise SystemExit(rc)\n"
                    "PY\n"
                    "  RC=$?\n"
                    "  set -e\n"
                    "fi\n"
                    "\n"
                    "exit \"$RC\"\n"
                    "EOF\n"
                    "chmod +x /run_tests.sh\n"
                ),
                timeout=30,
                workdir="/",
            )

            # Convenience: expose the harness runner under the repo root so the
            # agent can discover it via `ls`/`search` and run consistent tests.
            # Keep it out of `output_patch` via `.git/info/exclude` (baseline).
            self.run(
                "bash -lc "
                + shlex.quote(
                    "set -e\n"
                    f"cd '{self.repo_path}'\n"
                    "if [ ! -e ./run_tests.sh ]; then\n"
                    "  if git rev-parse --is-inside-work-tree >/dev/null 2>&1 && git ls-files --error-unmatch run_tests.sh >/dev/null 2>&1; then\n"
                    "    :\n"
                    "  else\n"
                    "    ln -sfn /run_tests.sh ./run_tests.sh || true\n"
                    "  fi\n"
                    "fi\n"
                ),
                timeout=10,
                workdir="/",
            )

            # Final safety: ensure we never leave a self-referential r2e_tests link
            # behind (it causes pytest to recurse into r2e_tests/r2e_tests/...).
            self.run(
                "bash -lc "
                + shlex.quote(
                    "if [ -d /root/r2e_tests ]; then\n"
                    "  rm -rf /root/r2e_tests/r2e_tests 2>/dev/null || true\n"
                    "  find /root/r2e_tests -maxdepth 2 -type l -exec rm -f {} + 2>/dev/null || true\n"
                    "fi\n"
                ),
                timeout=20,
                workdir="/",
            )

            # Ensure tool implementations are consistent across images.
            self._install_harness_tool_overrides()
        except Exception as e:
            self.logger.error(f"Error setting up environment: {repr(e)}")

    def get_task_instruction(self) -> str:
        # try getting the content inside of [ISSUE] [/ISSUE] using regex tags for ds['problem_statement'] else return ds['problem_statement']
        try:
            content = self.ds["problem_statement"]
            return re.search(r"\[ISSUE\](.*)\[/ISSUE\]", content, re.DOTALL).group(1)
        except Exception as e:
            return self.ds["problem_statement"]

    def _run_kubernetes(
        self,
        code: str,
        timeout: int = CMD_TIMEOUT,
        args: str = "",
        workdir: str = "",
    ) -> tuple[str, str]:
        """
        Kubernetes-specific method to execute code or commands in the pod, with a timeout.
        Mirrors the logic of the original Docker `run` method using Kubernetes API.
        """
        # Command includes 'timeout' and potentially 'cd <workdir> &&' from the main run method
        command = ""
        if workdir:
            # Use '&&' so that failure to change directory aborts the command
            command += f"cd {workdir} && "
        command += f"timeout {timeout} {code} {args}"
        full_command = ["/bin/sh", "-c", command]
        try:
            # Define the exec function call within a lambda for the executor
            def execute_command():
                resp = stream(
                    self.client.connect_get_namespaced_pod_exec,
                    self.container_name,
                    DEFAULT_NAMESPACE,
                    command=full_command,
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,  # Match docker exec_run settings
                    _preload_content=False,  # Important for streaming
                )
                # Read until the command exits, accumulating each channel
                combined_chunks = []
                stdout_chunks = []
                stderr_chunks = []
                while resp.is_open():
                    resp.update(timeout=1)  # wait for data
                    if resp.peek_stdout():
                        chunk = resp.read_stdout()
                        stdout_chunks.append(chunk)
                        combined_chunks.append(chunk)
                    if resp.peek_stderr():
                        chunk = resp.read_stderr()
                        stderr_chunks.append(chunk)
                        combined_chunks.append(chunk)
                resp.close()
                exit_code = resp.returncode
                combined_output = "".join(combined_chunks)
                return combined_output, exit_code

            # Execute with an overall timeout slightly larger than the command's timeout
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(execute_command)
                # Use timeout+10 as a buffer for k8s comms
                combined_output, exit_code = future.result(timeout=timeout + 5)

            # Process results - combined_output already preserves inter-leaved stdout/stderr
            output = combined_output

            if exit_code is None:  # Should not happen if command finished
                self.logger.error("Kubernetes exec: Exit code not found.")
                return output, "-1"  # Unknown error state

            if exit_code == 124:
                self.logger.error(f"Internal Timeout via 'timeout' command: {timeout}s")
                # Preserve the real timeout return code from `timeout` (124) so
                # callers can reliably gate on numeric return codes.
                return f"The command took too long to execute (>{timeout}s)", "124"

            if exit_code != 0:
                # Log format matches the docker version's error logging
                self.logger.error(
                    f"Kubernetes exec Error: Exit code {exit_code}\nError Message: {output}"
                )
                # Return combined output and numeric exit code (string) for consistency.
                return output, str(exit_code)

            # Remove ANSI escape codes and \r characters from the combined output
            output = re.sub(r"\x1b\[[0-9;]*m|\r", "", output)
            return output, str(exit_code)
        except concurrent.futures.TimeoutError:
            self.logger.error(f"Kubernetes exec Overall Timeout: {timeout + 5}s")
            return f"The command took too long to execute (>{timeout}s)", "-1"
        except client.ApiException as e:
            self.logger.error(f"Kubernetes API Error during exec: {e}")
            return f"Error executing command in pod: {repr(e)}", "-1"
        except Exception as e:
            self.logger.error(f"Unexpected error during Kubernetes exec: {repr(e)}")
            return f"Error: {repr(e)}", "-1"

    def run(
        self,
        code: str,
        timeout: int = CMD_TIMEOUT,
        args: str = "",
        workdir=None,
        type: str = None,
    ) -> tuple[str, str]:
        """
        General method to execute code or commands in the container, with a timeout.

        :param code: The code or command to execute.
        :param args: Arguments to pass to the code/script.
        :param workdir: The working directory inside the container (optional).
        :return: A tuple containing (output, error_message). If no error, error_message is the exit code (str).
        """
        exec_code = code
        exec_workdir = self.repo_path if workdir is None else workdir

        if self.backend == "kubernetes":
            return self._run_kubernetes(exec_code, timeout, args, workdir=exec_workdir)

        # Important: wrap the user's command in an inner shell for `timeout`,
        # otherwise shell constructs like `if ...; then ...; fi` break because
        # `timeout` expects an executable name (not a shell keyword).
        inner = (f"{exec_code} {args}").strip()
        # Provide stable env for python shims and tooling across images.
        repo_root = str(self.repo_path or "").strip()
        shims_dir = "/tmp/r2egym_shims"
        prefix = ""
        if repo_root:
            prefix += f"export REPO_ROOT={shlex.quote(repo_root)}; "
        prefix += f"export PYTHONPATH={shlex.quote(shims_dir)}:${{PYTHONPATH:-}}; "
        inner = prefix + inner
        command = f"timeout {timeout} /bin/sh -c {shlex.quote(inner)}"
        try:
            exec_result = None
            last_api_error = None
            for attempt in range(3):
                try:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                        # Notice we do NOT set tty=True here
                        future = executor.submit(
                            self.container.exec_run,
                            cmd=["/bin/sh", "-c", command],
                            # cmd=command,
                            workdir=exec_workdir,
                            stdout=True,
                            stderr=True,
                            environment={"PATH": DOCKER_PATH},
                        )
                        exec_result = future.result(timeout=timeout + 5)
                    break
                except docker.errors.APIError as e:
                    last_api_error = e
                    status = getattr(e, "status_code", None)
                    if status in (409, 429, 500, 503) and attempt < 2:
                        time.sleep(0.2 * (2**attempt))
                        continue
                    raise
            if exec_result is None and last_api_error is not None:
                raise last_api_error

            # Retrieve output and exit code
            output = exec_result.output.decode("utf-8", errors="replace")
            error_code = exec_result.exit_code

            if error_code == 124:
                self.logger.error(f"Internal Timeout: {timeout}s")
                # Preserve the real timeout return code from `timeout` (124) so
                # callers can reliably gate on numeric return codes.
                return f"The command took too long to execute (>{timeout}s)", "124"

            if error_code != 0:
                self.logger.error(
                    f"Error: Exit code {error_code} \nError Message: {output}"
                )
                # Return output and numeric exit code (string) for consistency.
                return output, str(error_code)

            # Remove ANSI escape codes and \r characters
            output = re.sub(r"\x1b\[[0-9;]*m|\r", "", output)
            return output, str(error_code)

        ## timeout
        except concurrent.futures.TimeoutError:
            self.logger.error(f"Timeout: {timeout}s")
            return f"The command took too long to execute (>{timeout}s)", "-1"

        except Exception as e:
            return f"Error: {repr(e)}", "-1"

    def demux_run(
        self, code: str, timeout: int = CMD_TIMEOUT, args: str = "", workdir=None
    ) -> tuple[str, str]:
        inner = (f"{code} {args}").strip()
        repo_root = str(self.repo_path or "").strip()
        shims_dir = "/tmp/r2egym_shims"
        prefix = ""
        if repo_root:
            prefix += f"export REPO_ROOT={shlex.quote(repo_root)}; "
        prefix += f"export PYTHONPATH={shlex.quote(shims_dir)}:${{PYTHONPATH:-}}; "
        inner = prefix + inner
        command = f"timeout {timeout} /bin/sh -c {shlex.quote(inner)}"
        try:
            exec_result = None
            last_api_error = None
            for attempt in range(3):
                try:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                        # Set demux=True to get separate stdout and stderr streams
                        future = executor.submit(
                            self.container.exec_run,
                            cmd=["/bin/sh", "-c", command],
                            workdir=self.repo_path if workdir is None else workdir,
                            demux=True,  # This is the key change
                            environment={"PATH": DOCKER_PATH},
                        )
                        exec_result = future.result(timeout=timeout + 5)
                    break
                except docker.errors.APIError as e:
                    last_api_error = e
                    status = getattr(e, "status_code", None)
                    if status in (409, 429, 500, 503) and attempt < 2:
                        time.sleep(0.2 * (2**attempt))
                        continue
                    raise
            if exec_result is None and last_api_error is not None:
                raise last_api_error

            # Unpack the result - when demux=True, output is a tuple of (stdout_data, stderr_data)
            output_data, error_data = exec_result.output
            error_code = exec_result.exit_code

            # Handle None cases and decode the outputs
            stdout = (
                output_data.decode("utf-8", errors="replace") if output_data else ""
            )
            stderr = error_data.decode("utf-8", errors="replace") if error_data else ""

            if error_code != 0:
                self.logger.error(
                    f"Error: Exit code {error_code} \nStdout Message: {stdout}, \nError Message: {stderr}"
                )
                return stdout, stderr, f"Error: Exit code {error_code}"

            return stdout, stderr, str(error_code)
        except Exception as e:
            return f"Error: {repr(e)}", f"Error: {repr(e)}", "-1"

    def _copy_to_container_kubernetes(self, src_path: str, dest_path: str):
        """
        Copy a file or directory from host into Kubernetes pod using tar over exec.
        """
        # Calculate destination directory and prepare in-memory tarball
        dest_dir = os.path.dirname(dest_path)
        tar_stream = io.BytesIO()
        with tarfile.open(fileobj=tar_stream, mode="w") as tar:
            tar.add(src_path, arcname=os.path.basename(dest_path))
        tar_stream.seek(0)

        # Retry with exponential backoff
        max_retries = 5
        retry_delay = 5  # Initial delay in seconds
        for attempt in range(max_retries):
            try:
                # Exec into pod to untar into the destination directory
                exec_command = ["tar", "xmf", "-", "-C", dest_dir]
                resp = stream(
                    self.client.connect_get_namespaced_pod_exec,
                    self.container_name,
                    DEFAULT_NAMESPACE,
                    command=exec_command,
                    stderr=True,
                    stdin=True,
                    stdout=True,
                    tty=False,
                    _preload_content=False,
                )
                # Stream the tar binary data into the pod
                resp.write_stdin(tar_stream.read())
                resp.close()
                break  # Success, exit the retry loop
            except Exception as e:
                if attempt < max_retries - 1:
                    self.logger.warning(f"Copy to container failed (attempt {attempt+1}/{max_retries}): {str(e)}")
                    time.sleep(retry_delay)
                    retry_delay *= 2  # Exponential backoff
                    retry_delay = min(retry_delay, 60)
                    tar_stream.seek(0)  # Reset the stream for the next attempt
                else:
                    self.logger.error(f"Copy to container failed after {max_retries} attempts: {str(e)}")
                    raise

    def copy_to_container(self, src_path: str, dest_path: str):
        """
        Copies a file or directory from the host into the container (Docker or Kubernetes).
        """
        if self.backend == "docker":
            tar_stream = io.BytesIO()
            with tarfile.open(fileobj=tar_stream, mode="w") as tar:
                tar.add(src_path, arcname=os.path.basename(dest_path))
            tar_stream.seek(0)
            self.container.put_archive(os.path.dirname(dest_path), tar_stream.read())
        else:
            # Kubernetes pod copy
            return self._copy_to_container_kubernetes(src_path, dest_path)

    @DeprecationWarning  # TODO: remove dependency on this method with new dockers
    def read_file(self, rel_file_path: str) -> str:
        output, _ = self.run(f"cat /{self.alt_path}/{rel_file_path}")
        return output

    def run_tests(self, timeout: int = 300) -> tuple[str, str]:
        # For r2e-style datasets (which provide test_file_codes/names), prefer the
        # harness-managed /run_tests.sh to avoid repo-provided runners that might
        # cd into /root/r2e_tests and break imports from the repo root.
        prefer_harness_runner = False
        try:
            prefer_harness_runner = (
                isinstance(self.ds, dict)
                and isinstance(self.ds.get("test_file_codes"), list)
                and isinstance(self.ds.get("test_file_names"), list)
            )
        except Exception:
            prefer_harness_runner = False

        if prefer_harness_runner:
            script = "/run_tests.sh"
        else:
        # Prefer the test runner colocated with the repo (per-commit images),
        # but keep compatibility with older images that may place it under alt_path
        # or at /run_tests.sh (SWE-bench style).
            candidates = [
                f"{self.repo_path}/run_tests.sh",
                f"{self.alt_path}/run_tests.sh",
                "/run_tests.sh",
            ]
            script = candidates[0]
            for cand in candidates:
                try:
                    # Avoid noisy error logs from `test -f` returning exit code 1.
                    out, code = self.run(
                        "bash -lc "
                        + shlex.quote(
                            f"if [ -f {shlex.quote(cand)} ]; then echo 1; else echo 0; fi"
                        ),
                        timeout=10,
                        workdir="/",
                    )
                    if out.strip() == "1":
                        script = cand
                        break
                except Exception:
                    continue

        # Ensure script exists (best-effort) and run it.
        output, error_code = self.run(f"bash {script}", timeout=timeout)
        # Remove ANSI escape codes and \r characters
        output = re.sub(r"\x1b\[[0-9;]*m|\r", "", output)
        return output, error_code

    def demux_run_tests(self) -> tuple[str, str, str]:
        prefer_harness_runner = False
        try:
            prefer_harness_runner = (
                isinstance(self.ds, dict)
                and isinstance(self.ds.get("test_file_codes"), list)
                and isinstance(self.ds.get("test_file_names"), list)
            )
        except Exception:
            prefer_harness_runner = False

        if prefer_harness_runner:
            script = "/run_tests.sh"
        else:
            candidates = [
                f"{self.repo_path}/run_tests.sh",
                f"{self.alt_path}/run_tests.sh",
                "/run_tests.sh",
            ]
            script = candidates[0]
            for cand in candidates:
                try:
                    out, code = self.run(
                        "bash -lc "
                        + shlex.quote(
                            f"if [ -f {shlex.quote(cand)} ]; then echo 1; else echo 0; fi"
                        ),
                        timeout=10,
                        workdir="/",
                    )
                    if out.strip() == "1":
                        script = cand
                        break
                except Exception:
                    continue
        stdout, stderr, error_code = self.demux_run(f"bash {script}")
        # Remove ANSI escape codes and \r characters
        stdout = re.sub(r"\x1b\[[0-9;]*m|\r", "", stdout)
        stderr = re.sub(r"\x1b\[[0-9;]*m|\r", "", stderr)
        return stdout, stderr, error_code

    def checkout(self, commit_hash: str) -> tuple[str, str]:
        output, error_code = self.run(f"git checkout {commit_hash}")
        return output, error_code

    def get_patch(self) -> str:
        """
        Get the diff of the current state of the repository.
        """
        # IMPORTANT: do NOT delete or mutate files here. Reward calculation may
        # run after patch extraction and relies on harness-injected artifacts
        # like `.venv` and `r2e_tests`. We rely on `.git/info/exclude` (set up in
        # `_ensure_git_baseline`) to keep those out of the diff.
        cmd = (
            "bash -lc "
            + shlex.quote(
                "set -e\n"
                f"cd '{self.repo_path}'\n"
                "git add -A\n"
                "git diff --cached\n"
            )
        )
        output, _ = self.run(cmd, timeout=60, workdir="/")
        return output

    def create_file(self, file_path: str, content: str) -> tuple[str, str]:
        # create a local file with the content
        uuid_ = uuid.uuid4()
        file_path_ = f"{file_path}_{uuid_}"
        file_path__ = os.path.join("/tmp", file_path_)
        with open(file_path__, "w") as f:
            f.write(content)
        # copy the file to the container
        self.copy_to_container(file_path__, f"/testbed/{file_path_}")
        self.run(f"mv /testbed/{file_path_} /{file_path}")

    def apply_patch(self, patch: str) -> tuple[str, str]:
        # store the patch locally in a file identifiable by docker container id and timestamp
        # must contain unique patch name with both timestamp and docker image name
        uuid_ = uuid.uuid4()
        patch_path = f"{self.container_name}_{uuid_}.patch"
        patch_path = os.path.join("/tmp", patch_path)
        with open(patch_path, "w") as f:
            f.write(patch)
        # copy the patch to / of the container
        self.copy_to_container(patch_path, f"/{patch_path}")
        # apply the patch
        output, error_code = self.run(f"git apply --whitespace=fix /{patch_path}")
        return output, error_code

    def reverse_patch(self, patch: str) -> tuple[str, str]:
        # store the patch locally in a file identifiable by docker container id and timestamp
        patch_path = f"{self.container_name}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.patch"
        patch_path = os.path.join("/tmp", patch_path)
        with open(patch_path, "w") as f:
            f.write(patch)
        # copy the patch to / of the container
        self.copy_to_container(patch_path, f"/{patch_path}")
        # apply the patch
        output, error_code = self.run(f"git apply -R /{patch_path}")
        return output, error_code

    def get_logs_eval(
        self, test_spec: TestSpec, content: str
    ) -> tuple[dict[str, str], bool]:
        """
        Retrieve evaluation results for a task instance from its corresponding log file

        Args:
            log_fp (str): path to log file
        Returns:
            bool: whether the patch applied successfully
            dict: status map

        modified from swebench/harness/grading.py
        """
        repo = test_spec.repo
        version = test_spec.version
        log_parser = MAP_REPO_TO_PARSER[repo]
        test_cmd = MAP_REPO_VERSION_TO_SPECS[repo][version]["test_cmd"]
        if isinstance(test_cmd, list):
            test_cmd = test_cmd[-1]

        # with open(log_fp) as f:
        # # TODO fix constant here
        bad_codes = list(
            filter(
                lambda x: x in content,
                [
                    APPLY_PATCH_FAIL,
                    RESET_FAILED,
                    TESTS_ERROR,
                    TESTS_TIMEOUT,
                ],
            )
        )
        if bad_codes:
            self.logger.error(f"Bad code found in log: {bad_codes}")
            return {}, False

        # elif not (START_TEST_OUTPUT in content and END_TEST_OUTPUT in content):
        #     # Test patch did not apply (should not happen at all)
        #     self.logger.error("Test patch did not apply")
        #     return {}, False

        # Get status map of evaluation results
        content = content.split(test_cmd)[-1]
        self.logger.info(f"using swebench log_parser for repo: {repo}")
        return log_parser(content, test_spec), True

    def parse_logs(self, log_output: str) -> dict:
        if self.swebench_verified:
            parsed_output, patch_apply_success = self.get_logs_eval(
                self.test_spec, log_output
            )
            return parsed_output
        else:
            return parse_log_fn(f"{self.repo_name}")(log_output)
    
    def _calculate_reward_swesmith(self, get_test_output=False, timeout: int = 300) -> float:
        self.reset_swesmith_tests()
        output, error_msg = self.run("/run_tests.sh", timeout=timeout)
        parse = self.parse_logs(output)
        
        fail2pass = [ ".".join(line.split("::")[1:]) for line in self.ds['FAIL_TO_PASS']]
        pass2pass = [ ".".join(line.split("::")[1:]) for line in self.ds['PASS_TO_PASS']]
        # @(Naman, Jas): Parse the output and return the reward. This implementation is a hack rn.
        if not parse:
            return 0.0
        
        # Check fail2pass
        for test_name in fail2pass:
            if test_name not in parse:
                # Check if test_name is substring of any key
                matching_key = next((k for k in parse.keys() if test_name in k), None)
                if matching_key is None:
                    return 0.0
                if parse[matching_key] != 'PASSED':
                    return 0.0
                test_name = matching_key
            if parse[test_name] != 'PASSED':
                return 0.0
        
        # Check pass2pass
        for test_name in pass2pass:
            if test_name not in parse:
                # Check if test_name is substring of any key
                matching_key = next((k for k in parse.keys() if test_name in k), None)
                if matching_key is None:
                    return 0.0
                test_name = matching_key
            if parse[test_name] != 'PASSED':
                return 0.0
        return 1.0


    def _calculate_reward_swebench(self, get_test_output=False, timeout: int = 300) -> float:
        # gt_test_patch = self.commit.get_patch(test_file=True,non_test_file=False)
        # self.apply_patch(gt_test_patch)
        out, _ = self.run(
            "/run_tests.sh", timeout=timeout
        )  # run the tests after applying the patch
        eval_status_map, found = self.get_logs_eval(self.test_spec, out)
        eval_ref = {
            KEY_INSTANCE_ID: self.test_spec.instance_id,
            FAIL_TO_PASS: self.test_spec.FAIL_TO_PASS,
            PASS_TO_PASS: self.test_spec.PASS_TO_PASS,
        }
        report = get_eval_tests_report(
            eval_status_map, eval_ref, eval_type=get_eval_type(self.test_spec)
        )
        success = get_resolution_status(report) == ResolvedStatus.FULL.value
        if get_test_output:
            return success, out
        return int(success)

    def _calculate_reward_r2e(self, get_test_output=False, timeout: int = 300) -> float:
        # calculate reward based for r2e-edit dockers
        output, error_code = self.run_tests(timeout=timeout)
        # print(output)x
        parse = self.parse_logs(output)
        parse = decolor_dict_keys(parse)
        try:
            expected_json = self.ds["expected_output_json"]
        except Exception as e:
            expected_json = self.read_file("expected_test_output.json")

        expected: dict = json.loads(expected_json)
        expected = decolor_dict_keys(expected)
        parse = {k.split(" - ")[0]: parse[k] for k in sorted(parse.keys())}
        expected = {k.split(" - ")[0]: expected[k] for k in sorted(expected.keys())}

        # Compare (robust):
        # - Only enforce expectations for tests explicitly present in `expected`.
        # - Treat `expected` as a *minimum* correctness contract:
        #     - If a test is expected PASSED, it must be PASSED.
        #     - If a test is expected FAILED/ERROR, we allow it to stay failing
        #       OR become PASSED (agents may fix more than the original commit).
        # This avoids false negatives when:
        # - pytest prints extra tests (parsed > expected),
        # - expected output only tracked a subset,
        # - agents validate using /run_tests.sh but also fix additional tests.
        missing_expected: list[str] = []
        mismatched_expected_pass: list[str] = []
        required_total = 0
        required_pass_total = 0
        required_pass_ok = 0
        required_present = 0

        match = True
        for k, exp_status in expected.items():
            if not k:
                continue
            required_total += 1
            got = parse.get(k)
            if got is None:
                missing_expected.append(k)
                match = False
                continue
            required_present += 1
            if exp_status == "PASSED":
                required_pass_total += 1
                if got == "PASSED":
                    required_pass_ok += 1
                else:
                    mismatched_expected_pass.append(k)
                    match = False
        reward = 1.0 if match else 0.0
        try:
            parsed_only = [k for k in parse.keys() if k and k not in expected]
        except Exception:
            parsed_only = []

        # Expose rich stats for callers (e.g., trajectory JSONL reporting).
        # Keep payload compact: lists are truncated to avoid bloating outputs.
        self.last_reward_details = {
            "expected_total": int(len(expected)),
            "parsed_total": int(len(parse)),
            "required_total": int(required_total),
            "required_present": int(required_present),
            "required_missing": int(len(missing_expected)),
            "required_expected_pass_total": int(required_pass_total),
            "required_expected_pass_ok": int(required_pass_ok),
            "missing_expected_samples": missing_expected[:20],
            "mismatched_expected_pass_samples": mismatched_expected_pass[:20],
            "parsed_only_total": int(len(parsed_only)),
            "parsed_only_samples": parsed_only[:20],
        }
        # If the caller wants the test output as well, return (reward, output)
        if get_test_output:
            return reward, output
        return reward

    def _calculate_reward(self, get_test_output=False, timeout: int = 300) -> float:
        if self.swebench_verified:
            return self._calculate_reward_swebench(get_test_output=get_test_output, timeout=timeout)
        elif self.swesmith:
            return self._calculate_reward_swesmith(get_test_output=get_test_output, timeout=timeout)
        else:
            return self._calculate_reward_r2e(get_test_output=get_test_output, timeout=timeout)

    def reset(self):
        self.stop_container()
        self.start_container(
            self.docker_image, self.command, self.container_name, **self.docker_kwargs
        )

    def close(self):
        self.stop_container()
        if self.backend == "docker":
            self.client.close()

    def run_swebv_regression(
        self, run_tests_regression: str | None = None, timeout: int = 300
    ) -> dict[str, str]:
        # run the regression tests for swebench verified dockers
        # copy the 'run_tests_regression' thing from ds into the container at /run_tests_regression.sh
        if run_tests_regression is None:
            run_tests_regression = self.ds["run_tests_regression"]

        with tempfile.NamedTemporaryFile("w") as f:
            f.write(run_tests_regression)
            f.flush()
            self.copy_to_container(f.name, "/run_tests_regression.sh")
        # make the script executable
        self.run("chmod +x /run_tests_regression.sh")

        # run the regression tests
        output, error_code = self.run("/run_tests_regression.sh", timeout=timeout)
        return output
        # return swebench_parse(self.ds, output)

    def start_new_branch(self, branch_name: str = "exp") -> tuple[str, str]:
        # ## save current branch-name
        # output, error_code = self.run("git branch --show-current")
        # self.current_branch = output.strip()
        # # new branch
        # output, error_code = self.run(f"git checkout -b {branch_name}")
        # # save commit hash

        output, error_code = self.run(
            "git config --global user.email 'you@example.com'"
        )
        output, error_code = self.run("git config --global user.name 'Your Name'")
        output, error_code = self.run("git rev-parse HEAD")
        self.current_commit = output.strip()
        return output, error_code

    def commit_after_step(self, step_idx: int) -> tuple[str, str]:
        # commit
        output, error_code = self.run("git add .")
        output, error_code = self.run(f"git commit -m '{step_idx}'")
        return output, error_code

    def undo_last_commit(self) -> tuple[str, str]:
        # undo last commit
        output, error_code = self.run("git reset --hard HEAD~1")
        return output, error_code

    def get_current_commit_hash(self) -> str:
        output, _ = self.run("git rev-parse HEAD")
        return output.strip()

    def soft_git_reset(self) -> tuple[str, str]:
        # soft reset to saved commit
        output, error_code = self.run(f"git reset --soft {self.current_commit}")

        # # checkout to saved branch
        # output, error_code = self.run(f"git checkout {self.current_branch}")

        return output, error_code
