#!/root/.venv/bin/python
"""
Description: Execute a bash command in the terminal, with Python version compatibility.

Parameters:
  --cmd (string, required): The bash command to execute. For example: --cmd 'python my_script.py'
  --timeout (int, optional): Command timeout. Values >= 1000 are treated as milliseconds; smaller values as seconds.
"""

import argparse
import subprocess
import sys
import os
import shutil
import shlex
from typing import Optional, Tuple

BLOCKED_BASH_COMMANDS = ["git", "ipython", "jupyter", "nohup"]

def _normalize_harness_paths_in_cmd(cmd: str) -> str:
    if not cmd:
        return cmd
    out = str(cmd)
    # Avoid global slash-collapsing here (could break URLs like https://...).
    # Only fix the common duplicated-root mistakes.
    while "/testbed/testbed" in out:
        out = out.replace("/testbed/testbed", "/testbed")
    while "/workspace/workspace" in out:
        out = out.replace("/workspace/workspace", "/workspace")
    return out


def _normalize_timeout_seconds(timeout: Optional[int]) -> Optional[int]:
    if timeout is None:
        return None
    try:
        t = int(timeout)
    except Exception:
        return None
    if t <= 0:
        return None
    # Heuristic: many callers pass milliseconds (e.g., 120000 == 120s).
    if t >= 1000:
        return max(1, t // 1000)
    return t


def _split_first_token(cmd: str) -> str:
    try:
        parts = shlex.split(cmd)
    except Exception:
        parts = cmd.strip().split()
    return parts[0] if parts else ""


def _bootstrap_path_prefix() -> str:
    """
    Best-effort: ensure common venv/bin locations are on PATH.

    This matters because we execute via `bash -lc`, and login shells may reset PATH,
    causing commands like `pytest` (installed in a venv) to be "not found" even
    when the package is present.
    """
    candidates = [
        os.path.join(os.getcwd(), ".venv", "bin"),
        "/root/.venv/bin",
        "/env/.venv/bin",
        "/opt/miniconda3/envs/testbed/bin",
    ]
    extra = [p for p in candidates if os.path.isdir(p)]
    if not extra:
        return ""
    joined = ":".join(extra)
    return f'export PATH="{joined}:$PATH"; '


def _select_python_interpreter() -> Optional[str]:
    candidates = [
        os.path.join(os.getcwd(), ".venv", "bin", "python"),
        "/root/.venv/bin/python",
        "/env/.venv/bin/python",
        "/opt/miniconda3/envs/testbed/bin/python",
    ]
    for p in candidates:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _maybe_rewrite_pytest(cmd: str) -> str:
    """
    If the user runs `pytest ...`, rewrite to `<python> -m pytest ...`.

    This avoids failures when `pytest` is installed in the venv but the console
    script is not on PATH (common under login shells).
    """
    s = (cmd or "").strip()
    if not s:
        return s
    # Already `python -m pytest ...` (including when python is an absolute path).
    if _is_pytest_invocation(s):
        return s
    try:
        parts = shlex.split(s)
    except Exception:
        return s
    if not parts:
        return s

    head = parts[0]
    is_pytest = head in ("pytest", "py.test") or head.endswith("/pytest") or head.endswith("/py.test")
    if not is_pytest:
        return s

    py = _select_python_interpreter()
    if not py:
        return s
    # Replace only the leading `pytest` token and keep the rest of the shell
    # command intact (avoid breaking operators like `|| true`).
    if not s.startswith(head):
        return s
    rest = s[len(head) :]
    if rest and not rest[0].isspace():
        return s
    return f"{shlex.quote(py)} -m pytest{rest}"


def _is_pytest_invocation(cmd: str) -> bool:
    s = (cmd or "").strip()
    if not s:
        return False
    try:
        parts = shlex.split(s)
    except Exception:
        parts = s.split()
    if not parts:
        return False

    head = parts[0]
    if head in ("pytest", "py.test") or head.endswith("/pytest") or head.endswith("/py.test"):
        return True
    base = os.path.basename(head)
    if base.startswith("python") and len(parts) >= 3 and parts[1] == "-m" and parts[2] == "pytest":
        return True
    return False


def _pytest_missing(stdout: str, stderr: str, *, returncode: int) -> bool:
    s = f"{stdout}\n{stderr}".lower()
    if "no module named pytest" in s:
        return True
    if returncode == 127 and "pytest" in s and "not found" in s:
        return True
    if "pytest" in s and "command not found" in s:
        return True
    return False


def _runner_missing(stdout: str, stderr: str, *, returncode: int) -> bool:
    s = f"{stdout}\n{stderr}".lower()
    if "run_tests.sh" not in s:
        return False
    if "no such file or directory" in s:
        return True
    if "run_tests.sh: not found" in s:
        return True
    if returncode == 127 and "run_tests.sh" in s and "not found" in s:
        return True
    return False


def _find_harness_runner() -> Optional[str]:
    candidates = [
        "/run_tests.sh",
        os.path.join(os.getcwd(), "run_tests.sh"),
        "/testbed/run_tests.sh",
        "/workspace/run_tests.sh",
    ]
    for p in candidates:
        try:
            if os.path.isfile(p):
                return p
        except Exception:
            continue
    return None


def _unwrap_redundant_shell_wrapper(cmd: str) -> Tuple[str, Optional[str]]:
    """
    This tool already runs commands under `bash -lc <cmd>`.

    Some agents redundantly (or incorrectly) wrap the command again, e.g.:
      - `bash -lc <cmd>`
      - `bash -c <cmd>`
      - `bash -l -c <cmd>`
      - `sh -c <cmd>`
    """
    s = (cmd or "").strip()
    if not s:
        return s, None

    try:
        parts = shlex.split(s)
    except Exception:
        parts = s.split()

    if not parts:
        return s, None

    head = parts[0]
    bash_heads = ("bash", "/bin/bash", "/usr/bin/bash")
    sh_heads = ("sh", "/bin/sh", "/usr/bin/sh")

    if head in bash_heads:
        if len(parts) >= 2 and parts[1] in ("-lc", "-c"):
            inner = " ".join(parts[2:]).strip()
            if not inner:
                return s, "Invalid command: `bash -lc`/`bash -c` requires a command string after it."
            return inner, None
        if "-c" in parts[1:]:
            c_idx = parts.index("-c")
            inner = " ".join(parts[c_idx + 1 :]).strip()
            if not inner:
                return s, "Invalid command: `bash -c` requires a command string after it."
            return inner, None

    if head in sh_heads and len(parts) >= 2 and parts[1] == "-c":
        inner = " ".join(parts[2:]).strip()
        if not inner:
            return s, "Invalid command: `sh -c` requires a command string after it."
        return inner, None

    return s, None


def run_command(cmd: str, *, timeout_s: Optional[int] = None):
    cmd = _bootstrap_path_prefix() + (cmd or "")
    bash = shutil.which("bash")
    if not bash and os.path.exists("/bin/bash"):
        bash = "/bin/bash"
    if bash:
        argv = [bash, "-lc", cmd]
    else:
        argv = ["/bin/sh", "-c", cmd]
    try:
        # Try to use the new parameters (Python 3.7+)
        return subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=timeout_s)
    except TypeError:
        # Fallback for Python 3.5 and 3.6:
        return subprocess.run(
            argv,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout_s,
        )


def main():
    parser = argparse.ArgumentParser(description="Execute a bash command.")
    parser.add_argument(
        "--cmd",
        required=True,
        help="The command (and optional arguments) to execute. For example: --cmd 'python my_script.py'",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Optional timeout (ms if >= 1000, else seconds).",
    )
    args = parser.parse_args()
    cmd, wrapper_err = _unwrap_redundant_shell_wrapper(args.cmd)
    cmd = _normalize_harness_paths_in_cmd(cmd)
    if wrapper_err:
        print("[STDOUT]\n")
        print("", "\n")
        print("[STDERR]\n")
        print(
            wrapper_err
            + "\nTip: pass the actual command directly to execute_bash (do not wrap it in `bash -lc`)."
        )
        return

    if not cmd.strip():
        # Non-interactive tool: treat empty cmd as a no-op.
        print("[STDOUT]\n")
        print("", "\n")
        print("[STDERR]\n")
        print("")
        return

    # Normalize common patterns like `pytest ...` -> `<python> -m pytest ...`.
    cmd = _maybe_rewrite_pytest(cmd)

    is_pytest = _is_pytest_invocation(cmd)

    # Check if the command is blocked
    first_token = _split_first_token(cmd)
    if first_token in BLOCKED_BASH_COMMANDS:
        print(
            f"Bash command '{first_token}' is not allowed. "
            "Please use a different command or tool."
        )
        sys.exit(1)

    timeout_s = _normalize_timeout_seconds(args.timeout)
    stderr_prefix = ""
    try:
        result = run_command(cmd, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        print(f"Error executing command:\n")
        print("[STDOUT]\n")
        print("", "\n")
        print("[STDERR]\n")
        print(f"Command timed out after {timeout_s}s")
        sys.exit(124)

    orig_rc = int(getattr(result, "returncode", 0) or 0)
    if _pytest_missing(result.stdout or "", result.stderr or "", returncode=orig_rc):
        runner = _find_harness_runner()
        if runner:
            stderr_prefix = f"[execute_bash] NOTE: pytest unavailable; ran `bash {runner}` instead.\n"
            try:
                runner_res = run_command(f"bash {shlex.quote(runner)}", timeout_s=timeout_s)
                if orig_rc == 0:
                    result = runner_res
                    result.returncode = 0
                else:
                    result = runner_res
            except subprocess.TimeoutExpired:
                print(f"Error executing command:\n")
                print("[STDOUT]\n")
                print("", "\n")
                print("[STDERR]\n")
                print(f"Command timed out after {timeout_s}s")
                sys.exit(124)

    if _runner_missing(result.stdout or "", result.stderr or "", returncode=orig_rc):
        runner = _find_harness_runner()
        if runner:
            stderr_prefix = f"[execute_bash] NOTE: runner missing; ran `bash {runner}` instead.\n"
            try:
                runner_res = run_command(f"bash {shlex.quote(runner)}", timeout_s=timeout_s)
                if orig_rc == 0:
                    result = runner_res
                    result.returncode = 0
                else:
                    result = runner_res
            except subprocess.TimeoutExpired:
                print(f"Error executing command:\n")
                print("[STDOUT]\n")
                print("", "\n")
                print("[STDERR]\n")
                print(f"Command timed out after {timeout_s}s")
                sys.exit(124)

    if result.returncode != 0:
        print(f"Error executing command:\n")
        print("[STDOUT]\n")
        print(result.stdout.strip(), "\n")
        print("[STDERR]\n")
        err = (result.stderr or "").strip()
        print((stderr_prefix + err).strip())
        sys.exit(result.returncode)

    print("[STDOUT]\n")
    print(result.stdout.strip(), "\n")
    print("[STDERR]\n")
    err = (result.stderr or "").strip()
    print((stderr_prefix + err).strip())


if __name__ == "__main__":
    main()
