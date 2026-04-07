#!/bin/bash

set -e

main() {
    echo "[apprise_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[apprise_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[apprise_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[apprise_install] requirements install failed, continuing"
    fi

    if [ -f "requirements-dev.txt" ]; then
        echo "[apprise_install] installing requirements-dev.txt (best-effort)"
        uv pip install -r requirements-dev.txt || echo "[apprise_install] dev requirements install failed, continuing"
    fi

    echo "[apprise_install] installing repository in editable mode"
    uv pip install -e . || uv pip install .

    echo "[apprise_install] installing pytest"
    uv pip install pytest
}

main "$@"

