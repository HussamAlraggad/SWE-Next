#!/bin/bash

set -e

main() {
    echo "[awesomepython_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[awesomepython_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[awesomepython_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[awesomepython_install] requirements install failed, continuing"
    fi

    echo "[awesomepython_install] installing repository in editable mode"
    uv pip install -e . || uv pip install .

    echo "[awesomepython_install] installing pytest"
    uv pip install pytest
}

main "$@"

