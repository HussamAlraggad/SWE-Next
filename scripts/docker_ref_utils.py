#!/usr/bin/env python3
from __future__ import annotations

import re

# Docker distribution reference name component:
#   [a-z0-9]+(?:[._-][a-z0-9]+)*
_REPO_COMPONENT_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")


def is_valid_repo_component(s: str) -> bool:
    s = (s or "").strip()
    return bool(s) and bool(_REPO_COMPONENT_RE.fullmatch(s))


def sanitize_repo_component(s: str) -> str:
    """
    Produce a Docker-reference-safe repo component.

    Strategy:
    - lower-case
    - replace any non [a-z0-9._-] with '-'
    - collapse runs of separators [._-]+ into a single '-'
    - strip leading/trailing '-'
    """
    s = (s or "").strip().lower()
    if not s:
        return "repo"
    s = re.sub(r"[^a-z0-9._-]+", "-", s)
    s = re.sub(r"[._-]+", "-", s)
    s = s.strip("-")
    return s or "repo"


def repo_component_for_repo_key(repo_key: str) -> str:
    """
    Map an internal repo key to a Docker Hub repository component.

    Keep legacy mapping (repo_key.lower()) when it is already valid.
    Only sanitize when needed to avoid breaking existing published repos.
    """
    legacy = (repo_key or "").strip().lower()
    if is_valid_repo_component(legacy):
        return legacy
    return sanitize_repo_component(legacy)


def dockerhub_repo_for_repo_key(*, namespace: str, repo_key: str, suffix: str) -> str:
    namespace = (namespace or "").strip()
    suffix = (suffix or "").strip()
    if not namespace:
        return ""
    comp = repo_component_for_repo_key(repo_key)
    return f"{namespace}/{comp}{suffix}"

