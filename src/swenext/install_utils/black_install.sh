#!/bin/bash

set -e

main() {
    PROFILE="${R2EGYM_ENV_PROFILE:-black_default}"
    echo "[black_install] using env profile: ${PROFILE}"

    echo "[black_install] creating venv with uv"
    uv venv --python=python3.11
    source .venv/bin/activate

    echo "[black_install] upgrading basic tooling (pip/setuptools/wheel)"
    uv pip install --upgrade pip setuptools wheel

    echo "[black_install] installing test requirements (if present)"
    if [ -f "test_requirements.txt" ]; then
        uv pip install -r test_requirements.txt
    fi

    echo "[black_install] installing pytest and common test utilities"
    # 优先使用按季度生成的环境 profile（如果存在），否则退回到基于
    # test_requirements.txt 的默认 pytest/pytest-xdist 选择逻辑。

    PROFILE_CFG_JSON_PATH="outputs/env_profiles/black_env_profiles.json"
    PROFILE_HAS_EXTRAS=0
    if [ -f "${PROFILE_CFG_JSON_PATH}" ]; then
        EXTRA_PKGS="$(
        .venv/bin/python - << 'PY'
import json
import os
from pathlib import Path

profile = os.environ.get("R2EGYM_ENV_PROFILE", "black_default")
cfg_path = Path("outputs/env_profiles/black_env_profiles.json")
if not cfg_path.exists():
    raise SystemExit(0)
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
env_cfg = cfg.get(profile) or {}
for pkg in env_cfg.get("extra_pip_installs", []):
    if isinstance(pkg, str) and pkg.strip():
        print(pkg.strip())
PY
        )"
        if [ -n "${EXTRA_PKGS}" ]; then
            PROFILE_HAS_EXTRAS=1
            echo "[black_install] applying profile-specific extra_pip_installs for ${PROFILE}"
            while IFS= read -r pkg; do
                [ -z "${pkg}" ] && continue
                echo "[black_install] uv pip install ${pkg}"
                uv pip install ${pkg}
            done <<< "${EXTRA_PKGS}"
        fi
    fi

    if [ "${PROFILE_HAS_EXTRAS}" -eq 0 ]; then
        echo "[black_install] no profile-specific extras; using default pytest heuristics"
        # 自动根据 test_requirements.txt 中的 pytest / pytest-xdist 约束来选择 pytest 版本：
        # - 如果 requirements 里没有显式约束，则默认安装 pytest>=7,<8；
        # - 如果存在 pytest-xdist>=3 且 pytest 的最小主版本号 <7，则将 pytest 提升到 >=7,<8，
        #   以避免旧 pytest + 新 xdist 导致的插件断言错误；
        # - 其它情况则保留 requirements 中的 pytest 版本，只加上 pytest-json-report。
        PYTEST_DECISION="default"
        if [ -f "test_requirements.txt" ]; then
            PYTEST_DECISION="$(.venv/bin/python - << 'PY'
import re
from pathlib import Path

req_path = Path("test_requirements.txt")
pytest_min_major: int | None = None
xdist_min_major: int | None = None

if req_path.exists():
    for line in req_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue

        m = re.match(r"pytest\\s*([<>=!~]+)\\s*([0-9][0-9\\.]+)", s, re.IGNORECASE)
        if m:
            op, ver = m.groups()
            try:
                major = int(ver.split(".", 1)[0])
            except ValueError:
                major = None
            if major is not None and op in {">=", ">", "=="}:
                pytest_min_major = (
                    major if pytest_min_major is None else min(pytest_min_major, major)
                )

        m = re.match(r"pytest-xdist\\s*([<>=!~]+)\\s*([0-9][0-9\\.]+)", s, re.IGNORECASE)
        if m:
            op, ver = m.groups()
            try:
                major = int(ver.split(".", 1)[0])
            except ValueError:
                major = None
            if major is not None and op in {">=", ">", "=="}:
                xdist_min_major = (
                    major if xdist_min_major is None else min(xdist_min_major, major)
                )

# 没有任何约束时，使用默认
if pytest_min_major is None and xdist_min_major is None:
    print("default")
# 如果 xdist 明确是 3.x 且 pytest 最小主版本号还在 7 以下，则提升 pytest
elif xdist_min_major is not None and xdist_min_major >= 3 and (
    pytest_min_major is None or pytest_min_major < 7
):
    print("pytest>=7,<8")
else:
    print("keep")
PY
            )"
        fi

        case "${PYTEST_DECISION}" in
            default)
                echo "[black_install] installing default pytest>=7,<8"
                uv pip install 'pytest>=7,<8' pytest-json-report || uv pip install pytest pytest-json-report
                ;;
            keep)
                echo "[black_install] keeping pytest version from test_requirements.txt"
                uv pip install pytest-json-report || true
                ;;
            *)
                echo "[black_install] overriding pytest to '${PYTEST_DECISION}' based on pytest/xdist constraints"
                uv pip install "${PYTEST_DECISION}" pytest-json-report || uv pip install pytest pytest-json-report
                ;;
        esac
    fi

    echo "[black_install] installing black in editable mode with extras"
    # Try to install with extras needed for tests; fall back to base install
    if ! uv pip install -e ".[d,jupyter]"; then
        uv pip install -e .
    fi

    echo "[black_install] verifying installation"
    python -c "import black; print(black.__version__)"
}

main "$@"
