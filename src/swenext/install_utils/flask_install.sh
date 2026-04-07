#!/bin/bash

set -e

main() {
    echo "[flask_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[flask_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[flask_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[flask_install] requirements install failed, continuing"
    fi

    echo "[flask_install] installing Flask in editable mode"
    uv pip install -e . || uv pip install .

    echo "[flask_install] installing pytest"
    uv pip install pytest
}

main "$@"

