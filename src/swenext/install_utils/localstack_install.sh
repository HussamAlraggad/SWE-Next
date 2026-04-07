#!/bin/bash

set -e

main() {
    echo "[localstack_install] creating venv with uv"
    # Use the default Python (3.12 in this environment), which provides
    # modern stdlib features such as enum.StrEnum required by newer
    # localstack versions.
    uv venv
    source .venv/bin/activate

    echo "[localstack_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[localstack_install] installing requirements.txt (best-effort)"
        uv pip install -r requirements.txt || echo "[localstack_install] requirements install failed, continuing"
    fi

    if [ -f "requirements-dev.txt" ]; then
        echo "[localstack_install] installing requirements-dev.txt (best-effort)"
        uv pip install -r requirements-dev.txt || echo "[localstack_install] dev requirements install failed, continuing"
    fi

    echo "[localstack_install] installing localstack in editable mode via pip (no deps)"
    # For historical localstack versions, pip/uv can still struggle to
    # evaluate some legacy localstack metadata. Treat these failures as
    # best-effort: tests can still import the in-tree `localstack` package
    # via the repo root on PYTHONPATH.
    .venv/bin/python -m pip install --no-deps -e . || \
        .venv/bin/python -m pip install --no-deps . || \
        echo "[localstack_install] editable install failed, continuing without it"

    echo "[localstack_install] installing pytest"
    .venv/bin/python -m pip install pytest
}

main "$@"
