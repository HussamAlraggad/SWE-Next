#!/bin/bash

set -e

main() {
    echo "[youget_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[youget_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[youget_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[youget_install] requirements install failed, continuing"
    fi

    echo "[youget_install] installing you-get in editable mode"
    uv pip install -e . || uv pip install .

    echo "[youget_install] installing pytest"
    uv pip install pytest
}

main "$@"

