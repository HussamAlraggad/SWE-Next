#!/bin/bash

set -e

main() {
    echo "[fastapi_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[fastapi_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[fastapi_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[fastapi_install] requirements install failed, continuing"
    fi

    if [ -f "requirements-tests.txt" ]; then
        echo "[fastapi_install] installing requirements-tests.txt (best-effort)"
        uv pip install -r requirements-tests.txt || echo "[fastapi_install] test requirements install failed, continuing"
    fi

    echo "[fastapi_install] installing fastapi in editable mode"
    uv pip install -e . || uv pip install .

    echo "[fastapi_install] installing pytest"
    uv pip install pytest
}

main "$@"

