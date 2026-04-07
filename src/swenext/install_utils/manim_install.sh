#!/bin/bash

set -e

main() {
    echo "[manim_install] creating venv with uv"
    uv venv --python=python3.10
    source .venv/bin/activate

    echo "[manim_install] upgrading pip/setuptools/wheel"
    uv pip install --upgrade pip setuptools wheel

    if [ -f "requirements.txt" ]; then
        echo "[manim_install] installing requirements.txt"
        uv pip install -r requirements.txt || echo "[manim_install] requirements install failed, continuing"
    fi

    echo "[manim_install] installing manim in editable mode"
    uv pip install -e . || uv pip install .

    echo "[manim_install] installing pytest"
    uv pip install pytest

    echo "[manim_install] verifying import"
    python -c "import manim; print(getattr(manim, '__version__', 'unknown'))"
}

main "$@"

