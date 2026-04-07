#!/bin/bash

set -e

main() {
    echo "[whisper_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[whisper_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[whisper_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[whisper_install] requirements install failed, continuing"
    fi

    echo "[whisper_install] installing whisper in editable mode"
    uv pip install -e . || uv pip install .

    echo "[whisper_install] installing pytest"
    uv pip install pytest
}

main "$@"

