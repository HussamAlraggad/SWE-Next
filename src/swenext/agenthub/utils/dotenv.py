import os
from pathlib import Path
from typing import Iterable

_DOTENV_CACHE: dict[str, str] = {}


def _strip_quotes(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
        return v[1:-1]
    return v


def _dotenv_candidates() -> list[Path]:
    candidates: list[Path] = []

    env_hint = (
        os.environ.get("PR_PIPELINE_ENV_PATH")
        or os.environ.get("PR_PIPELINE_ENV_PATH_EFFECTIVE")
        or os.environ.get("R2EGYM_DOTENV_PATH")
    )
    if env_hint:
        try:
            candidates.append(Path(env_hint))
        except Exception:
            pass

    # Try to resolve a project-root `.env` relative to this file (best-effort).
    try:
        here = Path(__file__).resolve()
        for p in list(here.parents)[:8]:
            candidates.append(p / ".env")
    except Exception:
        pass

    # Also check cwd and a few parents (common when running from outputs/...).
    try:
        cwd = Path.cwd().resolve()
        for p in [cwd, *cwd.parents[:8]]:
            candidates.append(p / ".env")
    except Exception:
        pass

    # De-dupe while preserving order.
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    return uniq


def _read_dotenv_value(var: str) -> str | None:
    """
    Read `var` from the first available dotenv candidate. Last assignment wins
    within a file. Returns None if not found.
    """
    if var in _DOTENV_CACHE:
        v = _DOTENV_CACHE[var]
        return v or None

    for env_path in _dotenv_candidates():
        if not env_path.is_file():
            continue
        try:
            found: str | None = None
            for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k != var:
                    continue
                v = _strip_quotes(v).replace("\r", "").strip()
                found = v
            if found:
                _DOTENV_CACHE[var] = found
                return found
        except Exception:
            continue

    _DOTENV_CACHE[var] = ""
    return None


def maybe_load_dotenv_keys_if_missing(keys: Iterable[str]) -> None:
    """
    Best-effort: if critical keys are missing from the environment, try to read
    them from a project-local `.env`.

    This makes multiprocessing + subprocess invocations more robust when `.env`
    was sourced without exporting, or when a worker starts with a stripped env.
    """
    missing = [k for k in keys if not (os.environ.get(k) or "").strip()]
    if not missing:
        return

    try:
        for k in missing:
            v = _read_dotenv_value(k)
            if v:
                os.environ[k] = v
    except Exception:
        pass
