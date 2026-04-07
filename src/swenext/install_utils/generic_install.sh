#!/bin/bash

set -e

main() {
    echo "[generic_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[generic_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[generic_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[generic_install] requirements install failed, continuing"
    fi

    if [ -f "requirements-dev.txt" ]; then
        echo "[generic_install] installing requirements-dev.txt (best-effort)"
        uv pip install -r requirements-dev.txt || echo "[generic_install] dev requirements install failed, continuing"
    fi

    # Best-effort install of the repository itself when it looks like a
    # normal Python package. For non-packaged repos this is a no-op.
    if [ -f "pyproject.toml" ] || [ -f "setup.py" ]; then
        echo "[generic_install] installing repository in editable mode"
        uv pip install -e . || uv pip install .
    fi

    echo "[generic_install] installing pytest"
    uv pip install pytest
}

main "$@"

