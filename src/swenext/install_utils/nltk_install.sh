#!/bin/bash

set -e

main() {
    echo "[nltk_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[nltk_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[nltk_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[nltk_install] requirements install failed, continuing"
    fi

    if [ -f "requirements-dev.txt" ]; then
        echo "[nltk_install] installing requirements-dev.txt (best-effort)"
        uv pip install -r requirements-dev.txt || echo "[nltk_install] dev requirements install failed, continuing"
    fi

    echo "[nltk_install] installing repository in editable mode"
    uv pip install -e . || uv pip install .

    echo "[nltk_install] installing pytest"
    uv pip install pytest
}

main "$@"

