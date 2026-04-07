#!/bin/bash

set -e

main() {
    echo "[tfmodels_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[tfmodels_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[tfmodels_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[tfmodels_install] requirements install failed, continuing"
    fi

    echo "[tfmodels_install] installing tensorflow/models in editable mode"
    uv pip install -e . || uv pip install .

    echo "[tfmodels_install] installing pytest"
    uv pip install pytest

    echo "[tfmodels_install] verifying import of top-level package (if any)"
    python - << 'PY'
try:
    import models  # many subpackages live under this namespace
    print("models package import ok")
except Exception as e:
    print("models import failed:", e)
PY
}

main "$@"

