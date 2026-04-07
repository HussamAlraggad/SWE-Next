#!/root/.venv/bin/python
"""
Description: Search for a term in either a directory or a single file.

Behavior:
* If `--path` points to a directory (default is `.`), we recursively search all non-hidden files and directories.
* If `--path` points to a file, we run `grep -n` on that file to find line numbers containing the search term.
* If more than 100 files match (directory search scenario), the tool will stop listing and inform you to narrow your search.
* If no files are found that match your search term, the tool will inform you of that as well.

**Parameters:**
  1. **search_term** (`string`, required): The term to search for in files.
  2. **path** (`string`, optional): The file or directory in which to search. If not provided, defaults to the current directory (i.e., `.`).
"""

import argparse
import os
import re
import sys
import subprocess

def _normalize_path(path: str) -> str:
    """
    Best-effort path normalization for common agent mistakes.

    In SWE-style containers, the repo root is typically /testbed or /workspace.
    Some agents accidentally duplicate the root segment (e.g. /testbed/testbed/...),
    which makes tools fail with "Directory not found".
    """
    if path is None:
        return path
    p = str(path).strip()
    # Strip trivial quoting from tool calls.
    if (p.startswith("'") and p.endswith("'")) or (p.startswith('"') and p.endswith('"')):
        p = p[1:-1]
    # Remove formatting artifacts (newlines/tabs) that sometimes leak into args.
    p = p.replace("\r", "").replace("\n", "").replace("\t", "")
    # Collapse repeated slashes.
    p = re.sub(r"/+", "/", p)
    # Fix duplicated root segments without creating filesystem symlink loops.
    while "/testbed/testbed" in p:
        p = p.replace("/testbed/testbed", "/testbed")
    while "/workspace/workspace" in p:
        p = p.replace("/workspace/workspace", "/workspace")
    return p

def search_in_directory(search_term: str, directory: str = ".", python_only: bool = False):
    """
    Searches for `search_term` in all non-hidden files under `directory`
    (or only in .py files if `python_only=True`), excluding hidden directories.
    Prints how many matches were found per file.
    """
    directory = os.path.realpath(_normalize_path(directory))
    # Normalize again after realpath so relative paths like `./testbed/...` don't
    # resolve to `/testbed/testbed/...` when cwd is already `/testbed`.
    directory = _normalize_path(directory)
    directory = os.path.realpath(directory)

    if not os.path.isdir(directory):
        # Fall back to current working directory (repo root in this harness).
        cwd = os.path.realpath(os.getcwd())
        cwd = _normalize_path(cwd)
        cwd = os.path.realpath(cwd)
        if os.path.isdir(cwd):
            directory = cwd
        else:
            # Best-effort: don't hard-fail the tool (avoid noisy exit code 1).
            print(f"Directory '{directory}' not found or not a directory.")
            sys.exit(0)

    matches = {}
    num_files_matched = 0

    for root, dirs, files in os.walk(directory):
        # Exclude hidden directories
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for file in files:
            # Skip hidden files
            if file.startswith("."):
                continue

            # If --python_only is set, only search .py files
            if python_only and not file.endswith(".py"):
                continue

            filepath = os.path.join(root, file)
            try:
                with open(filepath, "r", errors="ignore") as f:
                    file_matches = 0
                    for line_num, line in enumerate(f, 1):
                        if search_term in line:
                            file_matches += 1
                    if file_matches > 0:
                        matches[filepath] = file_matches
                        num_files_matched += 1
            except (UnicodeDecodeError, PermissionError):
                # Skip files that can't be read
                continue

    if not matches:
        print(f'No matches found for "{search_term}" in {directory}')
        sys.exit(0)

    # Summarize
    num_matches = sum(matches.values())
    if num_files_matched > 100:
        print(
            f'More than {num_files_matched} files matched for "{search_term}" in {directory}. '
            "Please narrow your search."
        )
        sys.exit(0)

    print(f'Found {num_matches} matches for "{search_term}" in {directory}:')

    # Print matched files
    for filepath, count in matches.items():
        relative_path = os.path.relpath(filepath, start=os.getcwd())
        if not relative_path.startswith("./"):
            relative_path = "./" + relative_path
        print(f"{relative_path} ({count} matches)")

    print(f'End of matches for "{search_term}" in {directory}')


def search_in_file(search_term: str, filepath: str):
    """
    Uses grep -n to search for `search_term` in a single file.
    Prints lines (with line numbers) where matches occur.
    """
    filepath = os.path.realpath(_normalize_path(filepath))
    filepath = _normalize_path(filepath)
    filepath = os.path.realpath(filepath)

    if not os.path.isfile(filepath):
        # Best-effort: don't hard-fail the tool (avoid noisy exit code 1).
        print(f"File '{filepath}' not found or is not a file.")
        sys.exit(0)

    try:
        # Try modern parameters if Python 3.7+ (capture_output, text)
        result = subprocess.run(
            ["grep", "-n", search_term, filepath],
            capture_output=True,
            text=True
        )
    except TypeError:
        # Fallback for Python 3.5/3.6
        result = subprocess.run(
            ["grep", "-n", search_term, filepath],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True
        )

    if result.returncode != 0:
        # grep exit code = 1 means "no matches", other non-zero exit code is a real error
        if result.returncode == 1:
            print(f'No matches found for "{search_term}" in {filepath}')
            sys.exit(0)
        else:
            # Something else went wrong
            print(f"Error executing grep:\n{result.stderr}")
            sys.exit(result.returncode)

    # Print the grep output directly
    print(f'Matches for "{search_term}" in {filepath}:')
    print(result.stdout.strip())


def _parse_bool(v: object) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "t", "yes", "y", "on"):
        return True
    if s in ("0", "false", "f", "no", "n", "off"):
        return False
    return bool(s)


def _sanitize_path_arg(raw: object) -> str:
    try:
        p = str(raw)
    except Exception:
        return "."
    if any(ch in p for ch in ("\n", "\r", "\t")):
        p = "".join(p.split())
    else:
        p = p.strip()
    return p or "."


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise ValueError(message)


def main():
    parser = _SafeParser(
        description="search tool: run subcommands such as `search` for files or directories."
    )
    parser.add_argument(
        "--search_term", help="Term to search for in files.", required=False
    )
    parser.add_argument(
        "--path",
        help="File or directory to search in (defaults to current dir).",
        default=".",
    )
    parser.add_argument(
        "--python_only",
        default=True,
        type=_parse_bool,
        help="If set, only search for matches in .py files when searching a directory."
    )
    parser.add_argument("--_caller", default=None, help=argparse.SUPPRESS)

    try:
        args, unknown = parser.parse_known_args()
    except Exception as e:
        print(f"[search] Argument error: {e}")
        sys.exit(0)

    args.path = _sanitize_path_arg(getattr(args, "path", "."))
    try:
        args.search_term = (str(getattr(args, "search_term", "") or "")).strip()
    except Exception:
        args.search_term = ""

    if not args.search_term:
        print("No search_term provided; skipping search.")
        sys.exit(0)

    # Normalize common harness path aliases.
    try:
        args.path = os.path.realpath(args.path)
        args.path = _normalize_path(args.path)
        args.path = os.path.realpath(args.path)
    except Exception:
        pass

    if not os.path.exists(args.path):
        try:
            args.path = os.path.realpath(os.getcwd())
        except Exception:
            args.path = "."

    if os.path.isfile(args.path):
        search_in_file(args.search_term, args.path)
    else:
        search_in_directory(args.search_term, args.path, python_only=args.python_only)


if __name__ == "__main__":
    main()
