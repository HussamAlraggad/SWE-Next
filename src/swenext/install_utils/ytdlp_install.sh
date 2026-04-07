#!/bin/bash

set -e

main() {
    echo "[ytdlp_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[ytdlp_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[ytdlp_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[ytdlp_install] requirements install failed, continuing"
    fi

    if [ -f "requirements.dev.txt" ]; then
        echo "[ytdlp_install] installing requirements.dev.txt (best-effort)"
        uv pip install -r requirements.dev.txt || echo "[ytdlp_install] dev requirements install failed, continuing"
    fi

    echo "[ytdlp_install] installing repository in editable mode"
    uv pip install -e . || uv pip install .

    echo "[ytdlp_install] installing pytest and test dependencies"
    uv pip install pytest pytest-asyncio || uv pip install pytest
}

main "$@"

