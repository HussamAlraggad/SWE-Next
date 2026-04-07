#!/usr/bin/env zsh
# NOTE: This script is zsh-only.

# ---- Strict mode (portable across zsh builds) ----
# Some zsh builds accept: set -euo pipefail ; others may not honor pipefail as expected.
# We do both: try bash-style, then enforce zsh-native PIPE_FAIL.
set -euo pipefail 2>/dev/null || set -euo
setopt PIPE_FAIL

# zsh-specific safety for glob qualifiers like *(N) / file(N)
setopt EXTENDED_GLOB
setopt NULL_GLOB

# Make Python logs/progress less buffered (also helps tqdm in logs)
export PYTHONUNBUFFERED="${PYTHONUNBUFFERED:-1}"
# Silence pip self-update notices (keeps logs clean)
export PIP_DISABLE_PIP_VERSION_CHECK="${PIP_DISABLE_PIP_VERSION_CHECK:-1}"

# 1. 解析运行根目录（输出隔离）与代码根目录（源码位置）
# - RUN_ROOT: 脚本“调用路径”所在目录（支持通过 symlink 从其它目录启动，把 outputs 隔离到该目录）
# - CODE_ROOT: 代码根目录（安装/运行 Python 代码用）。默认使用脚本真实所在目录；
#              仅当“非 symlink 启动”且 RUN_ROOT 看起来是完整项目（含 pyproject/setup）时，才用 RUN_ROOT。
SCRIPT_PATH_ABS="${0:a}"
SCRIPT_PATH_CANON="${0:A}"
RUN_ROOT="${SCRIPT_PATH_ABS:h}"
CODE_ROOT="${SCRIPT_PATH_CANON:h}"
if [[ "${SCRIPT_PATH_ABS}" == "${SCRIPT_PATH_CANON}" ]]; then
  if [[ -f "${RUN_ROOT}/pyproject.toml" || -f "${RUN_ROOT}/setup.py" || -f "${RUN_ROOT}/setup.cfg" ]]; then
    CODE_ROOT="${RUN_ROOT}"
  fi
fi
cd "${RUN_ROOT}"

# 2. 加载本地 .env（包含 OPENAI_API_KEY / LLM_ENV_MODEL / GITHUB_TOKEN 等）
load_dotenv_file() {
  local env_path="${1:-}"
  [[ -n "${env_path}" && -f "${env_path}" ]] || return 1

  # Record the effective dotenv path for downstream python scripts.
  export PR_PIPELINE_ENV_PATH_EFFECTIVE="${env_path}"

  # Ensure vars in .env are exported to subprocesses (python/docker/etc).
  # `set -a` is required for plain `KEY=VALUE` lines.
  set -a
  source "${env_path}"
  set +a

  # Normalize common secrets to avoid subtle CRLF issues.
  for k in OPENAI_API_KEY OPENAI_API_BASE OPENAI_BASE_URL OPENAI_API_VERSION \
    AZURE_OPENAI_API_KEY AZURE_API_KEY \
    DOCKERHUB_USERNAME DOCKERHUB_TOKEN DOCKERHUB_NAMESPACE \
    PR_DOCKERHUB_NAMESPACE PR_DOCKERHUB_SUFFIX \
    GITHUB_TOKEN GHAPI_TOKEN \
    DASHSCOPE_API_KEY GEMINI_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL; do
    if [[ -n "${(P)k:-}" ]]; then
      # IMPORTANT: keep the export attribute; otherwise python subprocesses won't see it.
      export "${k}=${${(P)k}//$'\r'/}"
    fi
  done
  return 0
}

# Load dotenv in a deterministic order:
# - PR_PIPELINE_ENV_PATH (explicit override)
# - RUN_ROOT/.env
# - CODE_ROOT/.env
if [[ -n "${PR_PIPELINE_ENV_PATH:-}" ]]; then
  load_dotenv_file "${PR_PIPELINE_ENV_PATH}" || true
fi
if [[ -f .env ]]; then
  load_dotenv_file ".env" || true
elif [[ -f "${CODE_ROOT}/.env" ]]; then
  load_dotenv_file "${CODE_ROOT}/.env" || true
fi

# Ensure PR_PIPELINE_ENV_PATH is set for downstream Python processes which
# implement their own dotenv loading (they should prefer PR_PIPELINE_ENV_PATH).
if [[ -z "${PR_PIPELINE_ENV_PATH:-}" ]] && [[ -n "${PR_PIPELINE_ENV_PATH_EFFECTIVE:-}" ]]; then
  export PR_PIPELINE_ENV_PATH="${PR_PIPELINE_ENV_PATH_EFFECTIVE}"
fi

# If we require LLM-generated problem statements, fail early when no API key is present.
if [[ "${PR_REQUIRE_PROBLEM_STATEMENT:-1}" == "1" ]] && [[ "${R2EGYM_SYN_ISSUE_DO_LLM:-1}" == "1" ]] && [[ -z "${OPENAI_API_KEY:-}" ]] && [[ -z "${DASHSCOPE_API_KEY:-}" ]] && [[ -z "${GEMINI_API_KEY:-}" ]] && [[ -z "${ANTHROPIC_AUTH_TOKEN:-}" ]] && [[ -z "${AZURE_OPENAI_API_KEY:-}" ]] && [[ -z "${AZURE_API_KEY:-}" ]]; then
  echo "[error] Missing LLM API key(s): set OPENAI_API_KEY (or DASHSCOPE_API_KEY/GEMINI_API_KEY/ANTHROPIC_AUTH_TOKEN/AZURE_OPENAI_API_KEY) in .env or export them before running." >&2
  echo "[hint] If you run the script from a separate WORKDIR, either copy .env there or set PR_PIPELINE_ENV_PATH=/path/to/.env" >&2
  exit 1
fi

# Additional provider-specific guard: if the configured LLM is OpenAI-family, require OPENAI_API_KEY.
_model_requires_openai_key() {
  local m="${1:-}"
  m="${m:l}"
  [[ -z "${m}" ]] && return 1
  # Accept both bare model names and provider-prefixed forms.
  [[ "${m}" == openai/* ]] && return 0
  [[ "${m}" == gpt-* ]] && return 0
  [[ "${m}" == o1* || "${m}" == o3* || "${m}" == o4* ]] && return 0
  return 1
}
if [[ "${R2EGYM_SYN_ISSUE_DO_LLM:-1}" == "1" ]] && _model_requires_openai_key "${R2EGYM_SYN_ISSUE_MODEL_NAME:-gpt-5-mini}" && [[ -z "${OPENAI_API_KEY:-}" ]]; then
  echo "[error] R2EGYM_SYN_ISSUE_MODEL_NAME=${R2EGYM_SYN_ISSUE_MODEL_NAME:-gpt-5-mini} requires OPENAI_API_KEY, but it is empty." >&2
  echo "[hint] Ensure .env is loaded and exported: set PR_PIPELINE_ENV_PATH=/path/to/.env, or run from the project root with .env present." >&2
  exit 1
fi

# Defaults: leave trajectories off unless user explicitly enables.
PR_GEN_TRAJ_FROM_ENV=0
if [[ -n "${PR_GEN_TRAJ+x}" ]]; then
  PR_GEN_TRAJ_FROM_ENV=1
fi
PR_GEN_SFT_TRAJ_FROM_ENV=0
if [[ -n "${PR_GEN_SFT_TRAJ+x}" ]]; then
  PR_GEN_SFT_TRAJ_FROM_ENV=1
fi
export PR_GEN_TRAJ="${PR_GEN_TRAJ:-0}"
export PR_GEN_SFT_TRAJ="${PR_GEN_SFT_TRAJ:-${PR_GEN_TRAJ}}"
# Repo-level concurrency. The runner uses a dynamic pool: it starts up to N
# repos at once, and whenever one finishes end-to-end, it schedules the next
# repo from the list.
#
# If you prefer safer incremental progress (less disk/CPU pressure), set this
# to 1.
export PR_PIPELINE_MAX_PARALLEL="${PR_PIPELINE_MAX_PARALLEL:-4}"
export PR_GEN_ENV_PROFILES="${PR_GEN_ENV_PROFILES:-1}"
export PR_REBUILD_ENV_PROFILES="${PR_REBUILD_ENV_PROFILES:-0}"
export PR_TRAJ_NUM_SHARDS="${PR_TRAJ_NUM_SHARDS:-10}"
export PR_TRAJ_MAX_PER_REPO="${PR_TRAJ_MAX_PER_REPO:-0}"
export PR_TRAJ_REBUILD_MISSING="${PR_TRAJ_REBUILD_MISSING:-0}"
export PR_TRAJ_LLM_NAME="${PR_TRAJ_LLM_NAME:-gpt-5-mini}"
if [[ -z "${PR_TRAJ_ENV_MODE+x}" || -z "${PR_TRAJ_ENV_MODE}" ]]; then
  if [[ -n "${DOCKERHUB_USERNAME:-}" && -n "${DOCKERHUB_TOKEN:-}" ]]; then
    export PR_TRAJ_ENV_MODE="final_image"
  else
    export PR_TRAJ_ENV_MODE="quarter_env"
  fi
fi
export PR_TRAJ_PUSH_AFTER_EACH="${PR_TRAJ_PUSH_AFTER_EACH:-0}"
export PR_BUILD_IMAGES="${PR_BUILD_IMAGES:-1}"
export PR_PUSH_IMAGES="${PR_PUSH_IMAGES:-1}"
export PR_UPDATE_DATASET_DOCKER_IMAGE_TAGS="${PR_UPDATE_DATASET_DOCKER_IMAGE_TAGS:-1}"
# Dataset correctness gates (defaults ON for dataset release runs).
export PR_REQUIRE_PROBLEM_STATEMENT="${PR_REQUIRE_PROBLEM_STATEMENT:-1}"
export PR_REQUIRE_HUB_DOCKER_IMAGE="${PR_REQUIRE_HUB_DOCKER_IMAGE:-1}"
export PR_FINALIZE_REPO_PR_JSONL="${PR_FINALIZE_REPO_PR_JSONL:-1}"
# Optional: when running in portable_dockerfile mode, allow using a single
# monolithic repo-dataset JSONL (e.g. outputs/all_new_commit_better_pr.jsonl)
# instead of per-repo outputs/repo_datasets/<repo>_pr.jsonl.
export PR_TRAJ_REPO_DATASET_PATH="${PR_TRAJ_REPO_DATASET_PATH:-}"
# Disk control
export PR_CLEANUP_AFTER_REPO="${PR_CLEANUP_AFTER_REPO:-1}"
# Docker build cache control (BuildKit). When enabled, prune build cache after a repo
# finishes end-to-end (traj + aggregated stats written). This can reclaim a lot of disk,
# but will slow down future docker builds (cache miss).
export PR_PRUNE_BUILD_CACHE_AFTER_REPO="${PR_PRUNE_BUILD_CACHE_AFTER_REPO:-1}"
# Safety: only perform destructive per-repo cleanup (shrinking outputs/repos and
# deleting outputs/*_pr data) if trajectory generation succeeded for that repo.
export PR_CLEANUP_REQUIRE_TRAJ_SUCCESS="${PR_CLEANUP_REQUIRE_TRAJ_SUCCESS:-1}"
# Safety: only perform destructive per-repo cleanup if the PR test-extract step
# (6.2b) succeeded. Prevents losing fetched PR data after a failed extraction.
export PR_CLEANUP_REQUIRE_TESTEXTRACT_SUCCESS="${PR_CLEANUP_REQUIRE_TESTEXTRACT_SUCCESS:-1}"
# Where to write trajectory outputs.
export PR_TRAJ_ROOT="${PR_TRAJ_ROOT:-outputs/traj}"
# Trajectory quality gate: enforce "reproduce -> edit -> reproduce -> tests -> finish"
# to avoid skipping baseline reproduction and getting derailed by unrelated full-suite failures.
export R2EGYM_ENFORCE_REPRO_STAGES="${R2EGYM_ENFORCE_REPRO_STAGES:-1}"
# Synthetic issue generation (used by repo_testextract.py); when disabled, syn_issue.json
# will contain "BLANK" and recipe/traj generation will skip those commits.
export R2EGYM_SYN_ISSUE_DO_LLM="${R2EGYM_SYN_ISSUE_DO_LLM:-1}"
# Safety: only push images when a build succeeded in this run.
export R2EGYM_PUSH_ONLY_IF_BUILT="${R2EGYM_PUSH_ONLY_IF_BUILT:-1}"
# Backwards-compatible override: when set, controls whether repo_testextract generates
# synthetic issues inline during extraction. Defaults to `R2EGYM_SYN_ISSUE_DO_LLM`.
export R2EGYM_SYN_ISSUE_DO_LLM_IN_EXTRACT="${R2EGYM_SYN_ISSUE_DO_LLM_IN_EXTRACT:-${R2EGYM_SYN_ISSUE_DO_LLM}}"
# Post-hoc synthetic issue generation: after exec summary is written, call the LLM only
# for NEW_COMMIT_BETTER commits (optionally capped by PR_TRAJ_MAX_PER_REPO).
export PR_SYN_ISSUE_POSTHOC="${PR_SYN_ISSUE_POSTHOC:-1}"
export R2EGYM_SYN_ISSUE_MODEL_NAME="${R2EGYM_SYN_ISSUE_MODEL_NAME:-gpt-5-mini}"

# Internal only: optionally embed env_profile_* fields into repo_datasets/*.jsonl.
# For releases we intentionally keep ONLY `dockerfile` as the environment spec.
export PR_EMBED_ENV_PROFILE_FIELDS="${PR_EMBED_ENV_PROFILE_FIELDS:-0}"

# 3. 把 GITHUB_TOKEN 映射到脚本预期的 GHAPI_TOKEN（store_repo_prs 用）
if [[ -n "${GITHUB_TOKEN:-}" ]]; then
  export GHAPI_TOKEN="$GITHUB_TOKEN"
fi

# 4. 准备 Python 环境（只在第一次会创建 venv），并安装当前项目为可编辑包
VENV_DIR="${CODE_ROOT}/.venv"
if [[ ! -d "${VENV_DIR}" ]]; then
  uv venv "${VENV_DIR}"
fi
source "${VENV_DIR}/bin/activate"

# 安装本项目（包含 swenext）
uv pip install -e "${CODE_ROOT}"

# 5. 解析命令行参数
TARGET_REPO=""
ONLY_REPOS=""
ONLY_FILE=""
CLEAN_CACHE=0

usage() {
  cat << 'EOF'
用法: run_pr_pipeline.zsh [repo_name] [--gen-traj 0|1] [--clean-cache] [--only repo1,repo2,...] [--only-file path]

  不带参数              : 跑 outputs/upstream_repos 下所有 git 仓库（全库模式）
  repo_name             : 只跑指定仓库（例如 fastapi、black）
  --only repo1,repo2,.. : 只跑指定列表（用于并行测试/续跑）
  --only-file path      : 从文件读取 repo 列表（每行一个；也支持逗号分隔），避免命令行太长
  --gen-traj 0|1        : 是否生成 traj（默认 0，仅跑到 traj 前最后一步；1=跑完整流程）
  --clean-cache         : 在运行前删除该仓库的缓存/产物（含 traj/recipes/日志/镜像），并清理本地 BuildKit cache（全局）

  常用环境变量：
    PR_PIPELINE_MAX_PARALLEL=4             # 并行跑多少个 repo
    PR_PRUNE_BUILD_CACHE_AFTER_REPO=1      # 每个 repo 完成后清理 Docker BuildKit build cache（省磁盘，但后续 build 会变慢）
    PR_GEN_TRAJ=0|1                        # 是否生成 traj（默认 0）
    PR_GEN_SFT_TRAJ=0|1                    # 是否生成 SFT traj（默认跟随 PR_GEN_TRAJ）
    PR_PIPELINE_ENV_PATH=/path/to/.env     # 显式指定要加载的 .env（当脚本在单独 WORKDIR 运行时很有用）
    PR_FINALIZE_REPO_PR_JSONL=0|1          # 每个 repo 结束前强制把 outputs/repo_datasets/<repo>_pr.jsonl 变成“最终形态”（默认 1）
    PR_REQUIRE_PROBLEM_STATEMENT=0|1       # 强制 NEW_COMMIT_BETTER 的 problem_statement 非 BLANK（默认 1）
    PR_REQUIRE_HUB_DOCKER_IMAGE=0|1        # 强制 pr.jsonl 的 docker_image 为 Docker Hub（非 local/，默认 1；需设置 PR_DOCKERHUB_NAMESPACE/DOCKERHUB_NAMESPACE/DOCKERHUB_USERNAME）
EOF
}

# Parse args in any order:
# - first positional (non-flag) argument is treated as repo_name
# - flags can appear before/after repo_name
while (( $# > 0 )); do
  case "$1" in
    --only)
      (( $# >= 2 )) || { echo "[error] --only requires an argument"; usage; exit 2; }
      ONLY_REPOS="$2"
      shift 2
      continue
      ;;
    --only-file)
      (( $# >= 2 )) || { echo "[error] --only-file requires an argument"; usage; exit 2; }
      ONLY_FILE="$2"
      shift 2
      continue
      ;;
    --gen-traj)
      (( $# >= 2 )) || { echo "[error] --gen-traj requires 0 or 1"; usage; exit 2; }
      if [[ "$2" != "0" && "$2" != "1" ]]; then
        echo "[error] --gen-traj expects 0 or 1"
        usage
        exit 2
      fi
      PR_GEN_TRAJ="$2"
      if (( PR_GEN_SFT_TRAJ_FROM_ENV == 0 )); then
        PR_GEN_SFT_TRAJ="$2"
      fi
      shift 2
      continue
      ;;
    --clean-cache)
      CLEAN_CACHE=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      if [[ -z "${TARGET_REPO}" && "$1" != -* ]]; then
        TARGET_REPO="$1"
        shift
        continue
      fi
      echo "Unknown argument: $1"
      usage
      exit 1
      ;;
  esac
  shift
done

UPSTREAM_ROOT="outputs/upstream_repos"
mkdir -p "${UPSTREAM_ROOT}"  # FIX: ensure exists for clone/symlink ops

REPOS_TO_RUN=()

normalize_github_origin() {
  local url="${1:-}"
  [[ -z "${url}" ]] && { echo ""; return 0; }

  url="${url%.git}"
  url="${url%/}"

  if [[ "${url}" == git@github.com:* ]]; then
    echo "${url#git@github.com:}"; return 0
  fi
  if [[ "${url}" == ssh://git@github.com/* ]]; then
    echo "${url#ssh://git@github.com/}"; return 0
  fi
  if [[ "${url}" == https://github.com/* ]]; then
    echo "${url#https://github.com/}"; return 0
  fi
  if [[ "${url}" == http://github.com/* ]]; then
    echo "${url#http://github.com/}"; return 0
  fi
  echo ""
}

# Docker reference repository-name component:
#   [a-z0-9]+([._-][a-z0-9]+)*
# We keep the legacy mapping (repo_key:l) when valid, and only sanitize when needed.
docker_repo_component_for_key() {
  local key="${1:-}"
  local s="${key:l}"
  local re='^[a-z0-9]+([._-][a-z0-9]+)*$'
  if [[ -n "${s}" && "${s}" =~ ${re} ]]; then
    echo "${s}"
    return 0
  fi
  # Sanitize:
  # - lower-case (done)
  # - replace any non [a-z0-9._-] with '-'
  # - collapse runs of separators to a single '-'
  # - strip leading/trailing '-'
  s="${s//[^a-z0-9._-]/-}"
  s="${s//[._-]##/-}"
  s="${s##-##}"
  s="${s%%-##}"
  [[ -z "${s}" ]] && s="repo"
  echo "${s}"
  return 0
}

# Build an origin->dirnames index once (include symlinks too; we still dedupe by slug later).
typeset -A ORIGIN_TO_DIRS
typeset -A DIR_TO_ORIGIN

_add_origin_index_for_dir() {
  # Add (dir_name -> origin) and (origin -> dir_name list), avoiding duplicates.
  local dpath="${1:-}"
  [[ -z "${dpath}" ]] && return 0
  [[ -e "${dpath}/.git" ]] || return 0

  local dir_name="${dpath:t}"
  local origin_url origin
  origin_url="$(git -C "${dpath}" config --get remote.origin.url 2>/dev/null || true)"
  origin="$(normalize_github_origin "${origin_url}")"
  DIR_TO_ORIGIN[${dir_name}]="${origin}"
  [[ -z "${origin}" ]] && return 0

  local existing="${ORIGIN_TO_DIRS[${origin}]:-}"
  if [[ -n "${existing}" ]]; then
    local found=0 alt
    for alt in ${(f)existing}; do
      [[ "${alt}" == "${dir_name}" ]] && { found=1; break; }
    done
    if (( found == 0 )); then
      ORIGIN_TO_DIRS[${origin}]+=$'\n'
      ORIGIN_TO_DIRS[${origin}]+="${dir_name}"
    fi
  else
    ORIGIN_TO_DIRS[${origin}]="${dir_name}"
  fi
}

# Auto-clone repos from packages_python_filtered.csv when no explicit selection is given.
# If the CSV is not found, fall back to the existing behavior of scanning outputs/upstream_repos/.
if [[ -z "${TARGET_REPO}" && -z "${ONLY_REPOS}" && -z "${ONLY_FILE}" ]]; then
  _csv_found=""
  for _csv_candidate in \
    "${CODE_ROOT}/data/packages_python_filtered/packages_python_filtered.csv" \
    "${CODE_ROOT}/data/packages_python_filtered.csv"; do
    if [[ -f "${_csv_candidate}" ]]; then
      _csv_found="${_csv_candidate}"
      break
    fi
  done
  if [[ -n "${_csv_found}" ]]; then
    echo "[info] packages_python_filtered.csv found: ${_csv_found}"
    echo "[info] Cloning missing repos into ${UPSTREAM_ROOT} ..."
    python - "${_csv_found}" "${UPSTREAM_ROOT}" <<'PY'
import csv, subprocess, sys
from pathlib import Path
csv_path, upstream_root = Path(sys.argv[1]), Path(sys.argv[2])
upstream_root.mkdir(parents=True, exist_ok=True)
cloned = skipped = failed = 0
with csv_path.open(newline="", encoding="utf-8") as f:
    for row in csv.DictReader(f):
        slug = (row.get("repo_name") or "").strip()
        if not slug or "/" not in slug:
            continue
        dest = upstream_root / slug.replace("/", "_")
        if dest.is_dir() and (dest / ".git").exists():
            skipped += 1
            continue
        print(f"[clone] {slug}", flush=True)
        r = subprocess.run(
            ["git", "clone", "--depth", "1", f"https://github.com/{slug}.git", str(dest)],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            (dest / ".swenext_slug").write_text(slug)
            cloned += 1
        else:
            print(f"[WARN] clone failed: {slug}: {r.stderr.strip()[:200]}", flush=True)
            failed += 1
print(f"[info] clone summary: cloned={cloned} skipped={skipped} failed={failed}", flush=True)
PY
  fi
fi

if [[ -d "${UPSTREAM_ROOT}" ]]; then
  for d in "${UPSTREAM_ROOT}"/*(N); do
    [[ -e "${d}/.git" ]] || continue
    _add_origin_index_for_dir "${d}"
  done
fi

resolve_repo_token_to_repo_key() {
  local token="${1:-}"
  token="${token//[[:space:]]/}"
  [[ -z "${token}" ]] && { echo ""; return 0; }

  # Convenience: allow passing exec-summary filenames or paths (e.g.
  # "outputs/exec_summaries/foo_exec_summary.jsonl") to --only/--only-file.
  # This helps when users build lists from `ls outputs/exec_summaries/*`.
  if [[ "${token}" == *.jsonl ]]; then
    token="${token##*/}"
    token="${token%_exec_summary.jsonl}"
    token="${token%.jsonl}"
  fi

  if [[ "${token}" == */* ]]; then
    if [[ "${token}" == */*/* ]]; then
      echo ""; return 0
    fi
    local owner="${token%%/*}"
    local repo="${token#*/}"
    if [[ -z "${owner}" || -z "${repo}" ]]; then
      echo ""; return 0
    fi
    if ! [[ "${owner}" =~ '^[A-Za-z0-9_.-]+$' ]] || ! [[ "${repo}" =~ '^[A-Za-z0-9_.-]+$' ]]; then
      echo ""; return 0
    fi
  else
    if ! [[ "${token}" =~ '^[A-Za-z0-9_.-]+$' ]]; then
      echo ""; return 0
    fi
  fi

  if [[ -e "${UPSTREAM_ROOT}/${token}/.git" ]]; then
    echo "${token}"; return 0
  fi

  if [[ "${token}" == */* ]]; then
    local mapped="${ORIGIN_TO_DIRS[${token}]:-}"
    if [[ -n "${mapped}" ]]; then
      local expected="${token//\//_}"
      local alts=("${(f)mapped}")
      local chosen="" alt
      for alt in "${alts[@]}"; do
        if [[ "${alt}" == "${expected}" ]]; then
          chosen="${alt}"; break
        fi
      done
      [[ -z "${chosen}" ]] && chosen="${alts[1]:-}"
      if [[ -n "${chosen}" && -e "${UPSTREAM_ROOT}/${chosen}/.git" ]]; then
        echo "${chosen}"; return 0
      fi
    fi
    echo "${token//\//_}"; return 0
  fi

  echo "${token}"
}

repo_slug_for_key() {
  local repo_key="${1:-}"
  [[ -z "${repo_key}" ]] && { echo ""; return 0; }

  local slug_path="${UPSTREAM_ROOT}/${repo_key}/.swenext_slug"
  if [[ -f "${slug_path}" ]]; then
    local slug
    slug="$(< "${slug_path}")"
    slug="${slug//$'\r'/}"
    slug="${slug//[[:space:]]/}"
    if [[ -n "${slug}" && "${slug}" == */* ]]; then
      echo "${slug}"; return 0
    fi
  fi

  if [[ -e "${UPSTREAM_ROOT}/${repo_key}/.git" ]]; then
    local origin_url origin
    origin_url="$(git -C "${UPSTREAM_ROOT}/${repo_key}" config --get remote.origin.url 2>/dev/null || true)"
    origin="$(normalize_github_origin "${origin_url}")"
    [[ -n "${origin}" ]] && { echo "${origin}"; return 0; }
  fi

  # Fallback: legacy internal keys resolved by Python
  python - "${repo_key}" <<'PY'
import sys
from swenext.repo_analysis.repo_analysis_args import RepoName
from swenext.repo_analysis.store_repo_prs import _resolve_owner_repo

key = (sys.argv[1] or "").strip()
if not key:
    print("")
    raise SystemExit(0)

try:
    rn = RepoName(key)
except Exception:
    print("")
    raise SystemExit(0)

try:
    s = _resolve_owner_repo(rn)
except Exception:
    s = None
if not s:
    print("")
else:
    print(f"{s[0]}/{s[1]}")
PY
}

ensure_upstream_repo_dir() {
  local repo_key="${1:-}"
  local slug_override="${2:-}"
  [[ -z "${repo_key}" ]] && return 1

  mkdir -p "${UPSTREAM_ROOT}"  # FIX: ensure exists even if caller forgot

  local dest="${UPSTREAM_ROOT}/${repo_key}"

  if [[ -L "${dest}" && ! -e "${dest}" ]]; then
    rm -f "${dest}" || true
  fi

  if [[ -e "${dest}/.git" ]]; then
    local _slug_to_write=""
    if [[ -n "${slug_override}" && "${slug_override}" == */* ]]; then
      _slug_to_write="${slug_override}"
    else
      local _origin_url _origin
      _origin_url="$(git -C "${dest}" config --get remote.origin.url 2>/dev/null || true)"
      _origin="$(normalize_github_origin "${_origin_url}")"
      [[ -n "${_origin}" ]] && _slug_to_write="${_origin}"
    fi
    [[ -n "${_slug_to_write}" ]] && echo "${_slug_to_write}" > "${dest}/.swenext_slug" 2>/dev/null || true
    return 0
  fi

  if [[ -e "${dest}" && ! -L "${dest}" ]]; then
    echo "[error] upstream path exists but is not a git repo/symlink: ${dest}" >&2
    return 1
  fi

  local slug
  if [[ -n "${slug_override}" && "${slug_override}" == */* ]]; then
    slug="${slug_override}"
  else
    slug="$(repo_slug_for_key "${repo_key}")"
  fi
  if [[ -z "${slug}" ]]; then
    echo "[error] cannot resolve GitHub slug for repo_key=${repo_key}" >&2
    return 1
  fi

  local mapped="${ORIGIN_TO_DIRS[${slug}]:-}"
  if [[ -n "${mapped}" ]]; then
    local expected="${slug//\//_}"
    local alts=("${(f)mapped}")
    local chosen="" alt
    for alt in "${alts[@]}"; do
      if [[ "${alt}" == "${expected}" ]]; then
        chosen="${alt}"; break
      fi
    done
    [[ -z "${chosen}" ]] && chosen="${alts[1]:-}"
    if [[ -z "${chosen}" || ! -e "${UPSTREAM_ROOT}/${chosen}/.git" ]]; then
      echo "[error] mapped upstream dir missing or not a git repo: ${UPSTREAM_ROOT}/${chosen}" >&2
      return 1
    fi
    if [[ -L "${dest}" ]]; then
      rm -f "${dest}" || true
    fi
    ln -s "${chosen}" "${dest}"
    # index dest too (symlink name)
    _add_origin_index_for_dir "${dest}" || true
  else
    if [[ "${PR_AUTO_CLONE_UPSTREAM:-1}" != "1" ]]; then
      echo "[error] no local upstream clone found for ${repo_key} (slug=${slug}) under ${UPSTREAM_ROOT}" >&2
      echo "[hint] set PR_AUTO_CLONE_UPSTREAM=1 to auto-clone missing upstream repos" >&2
      return 1
    fi
    echo "[info] cloning upstream repo for ${repo_key}: https://github.com/${slug}.git" >&2
    git clone "https://github.com/${slug}.git" "${dest}"
    # FIX: refresh index after clone (so later tokens in same run see it)
    _add_origin_index_for_dir "${dest}" || true
  fi

  echo "${slug}" > "${dest}/.swenext_slug" 2>/dev/null || true
  return 0
}

# ---- Repo selection ----
if [[ -n "${ONLY_FILE}" ]]; then
  typeset -a UNKNOWN_REPO_TOKENS=()
  typeset -a MISSING_UPSTREAM_TOKENS=()
  typeset -i PR_TOKEN_WARN_LIMIT_VALUE=${PR_TOKEN_WARN_LIMIT:-20}
  if [[ ! -f "${ONLY_FILE}" ]]; then
    echo "[error] --only-file not found: ${ONLY_FILE}" >&2
    exit 2
  fi
  RAW_LIST="$(tr '\n' ',' < "${ONLY_FILE}")"
  IFS=',' read -rA _only_arr <<< "${RAW_LIST}"
  for r in "${_only_arr[@]}"; do
    r="${r//[[:space:]]/}"
    [[ -z "$r" ]] && continue
    repo_key="$(resolve_repo_token_to_repo_key "${r}")"
    if [[ -z "${repo_key}" ]]; then
      UNKNOWN_REPO_TOKENS+=("${r}")
      if (( ${#UNKNOWN_REPO_TOKENS[@]} <= PR_TOKEN_WARN_LIMIT_VALUE )); then
        echo "[WARN] Unknown/unsupported repo token, skipping: ${r}" >&2
      fi
      continue
    fi
    if ! ensure_upstream_repo_dir "${repo_key}" "${r}"; then
      MISSING_UPSTREAM_TOKENS+=("${r}=>${repo_key}")
      if (( ${#MISSING_UPSTREAM_TOKENS[@]} <= PR_TOKEN_WARN_LIMIT_VALUE )); then
        echo "[WARN] Upstream missing, skipping: ${repo_key} (from ${r})" >&2
      fi
      continue
    fi
    REPOS_TO_RUN+=("${repo_key}")
  done
  if (( ${#UNKNOWN_REPO_TOKENS[@]} > 0 || ${#MISSING_UPSTREAM_TOKENS[@]} > 0 )); then
    mkdir -p outputs
    {
      for t in "${UNKNOWN_REPO_TOKENS[@]}"; do echo "UNKNOWN\t${t}"; done
      for t in "${MISSING_UPSTREAM_TOKENS[@]}"; do echo "NO_UPSTREAM\t${t}"; done
    } > outputs/repo_token_parse_warnings.txt
    echo "[info] Wrote token parse warnings to outputs/repo_token_parse_warnings.txt" >&2
  fi
elif [[ -n "${ONLY_REPOS}" ]]; then
  typeset -a UNKNOWN_REPO_TOKENS=()
  typeset -a MISSING_UPSTREAM_TOKENS=()
  typeset -i PR_TOKEN_WARN_LIMIT_VALUE=${PR_TOKEN_WARN_LIMIT:-20}
  IFS=',' read -rA _only_arr <<< "${ONLY_REPOS}"
  for r in "${_only_arr[@]}"; do
    r="${r//[[:space:]]/}"
    [[ -z "$r" ]] && continue
    repo_key="$(resolve_repo_token_to_repo_key "${r}")"
    if [[ -z "${repo_key}" ]]; then
      UNKNOWN_REPO_TOKENS+=("${r}")
      if (( ${#UNKNOWN_REPO_TOKENS[@]} <= PR_TOKEN_WARN_LIMIT_VALUE )); then
        echo "[WARN] Unknown/unsupported repo token, skipping: ${r}" >&2
      fi
      continue
    fi
    if ! ensure_upstream_repo_dir "${repo_key}" "${r}"; then
      MISSING_UPSTREAM_TOKENS+=("${r}=>${repo_key}")
      if (( ${#MISSING_UPSTREAM_TOKENS[@]} <= PR_TOKEN_WARN_LIMIT_VALUE )); then
        echo "[WARN] Upstream missing, skipping: ${repo_key} (from ${r})" >&2
      fi
      continue
    fi
    REPOS_TO_RUN+=("${repo_key}")
  done
  if (( ${#UNKNOWN_REPO_TOKENS[@]} > 0 || ${#MISSING_UPSTREAM_TOKENS[@]} > 0 )); then
    mkdir -p outputs
    {
      for t in "${UNKNOWN_REPO_TOKENS[@]}"; do echo "UNKNOWN\t${t}"; done
      for t in "${MISSING_UPSTREAM_TOKENS[@]}"; do echo "NO_UPSTREAM\t${t}"; done
    } > outputs/repo_token_parse_warnings.txt
    echo "[info] Wrote token parse warnings to outputs/repo_token_parse_warnings.txt" >&2
  fi
elif [[ -n "${TARGET_REPO}" ]]; then
  repo_key="$(resolve_repo_token_to_repo_key "${TARGET_REPO}")"
  if [[ -z "${repo_key}" ]]; then
    echo "[error] Unknown/unsupported repo token: ${TARGET_REPO}" >&2
    exit 1
  fi
  if ! ensure_upstream_repo_dir "${repo_key}" "${TARGET_REPO}"; then
    echo "[error] Upstream repo missing for repo_key=${repo_key} (from ${TARGET_REPO})" >&2
    exit 1
  fi
  REPOS_TO_RUN=("${repo_key}")
else
  # 全库模式：遍历 outputs/upstream_repos 下所有 git repo（包含 symlink），slug 去重。
  typeset -A SEEN_SLUG=()
  for d in "${UPSTREAM_ROOT}"/*(N); do
    [[ -e "${d}/.git" ]] || continue
    repo_key="${d:t}"

    origin_url="$(git -C "${d}" config --get remote.origin.url 2>/dev/null || true)"
    slug="$(normalize_github_origin "${origin_url}")"
    if [[ -n "${slug}" ]]; then
      if [[ -n "${SEEN_SLUG[${slug}]:-}" ]]; then
        continue
      fi
      SEEN_SLUG[${slug}]=1
      echo "${slug}" > "${d}/.swenext_slug" 2>/dev/null || true
      DIR_TO_ORIGIN[${repo_key}]="${slug}"
      _add_origin_index_for_dir "${d}" || true
    fi
    REPOS_TO_RUN+=("${repo_key}")
  done
fi

if (( ${#REPOS_TO_RUN[@]} == 0 )); then
  echo "No upstream git repos found under ${UPSTREAM_ROOT}."
  exit 0
fi

mkdir -p outputs
printf "%s\n" "${REPOS_TO_RUN[@]}" > outputs/repos_to_run.txt
echo "[info] Will process ${#REPOS_TO_RUN[@]} repos. List saved to outputs/repos_to_run.txt"

# Build aggregated commit exec stats from exec_summaries. We run this:
# - at the end of the whole pipeline (existing behavior), and
# - after each repo finishes (so partial progress is still usable if interrupted).
update_aggregated_commit_exec_stats() {
  local lock="/tmp/swe_next2_commit_exec_stats.lock"
  mkdir -p outputs
  if command -v flock >/dev/null 2>&1; then
    flock "${lock}" python "${CODE_ROOT}/scripts/build_commit_exec_stats.py" \
      --exec-summaries-dir "outputs/exec_summaries" \
      --output-path "outputs/commit_exec_stats.json" \
      --key-mode repo_slug \
      --also-write-repo-key-path "outputs/commit_exec_stats_by_key.json" || true
  else
    python "${CODE_ROOT}/scripts/build_commit_exec_stats.py" \
      --exec-summaries-dir "outputs/exec_summaries" \
      --output-path "outputs/commit_exec_stats.json" \
      --key-mode repo_slug \
      --also-write-repo-key-path "outputs/commit_exec_stats_by_key.json" || true
  fi
}

# If we are interrupted (Ctrl+C / SIGTERM), try to write the aggregated stats
# before exiting so we don't lose the partial run's index.
trap 'update_aggregated_commit_exec_stats' EXIT

# 7. 清理缓存
clean_repo_cache() {
  local repo="$1"
  echo "Cleaning cached outputs for ${repo} ... (RUN_ROOT=${PWD})"

  rm -rf "outputs/commit_data_pr/${repo}" || true
  rm -rf "outputs/test_data_pr/${repo}" || true

  if [[ -d "outputs/repos" ]]; then
    rm -rf "outputs/repos/${repo}" || true
    find "outputs/repos" -maxdepth 1 -type d -name "${repo}_*" -exec rm -rf {} + || true
  fi

  rm -f "outputs/repo_datasets/${repo}_pr.jsonl" || true
  rm -f "outputs/repo_datasets/${repo}_pr_lite.jsonl" || true
  rm -f "outputs/repo_datasets/${repo}_pr_new_commit_better_recipes.jsonl" || true
  rm -rf "outputs/repo_datasets/meta/${repo}" || true

  rm -f "outputs/pr_stats/${repo}.json" || true
  rm -f "outputs/exec_summaries/${repo}_exec_summary.jsonl" || true

  rm -f "outputs/env_profiles/${repo}_env_profiles.json" || true
  rm -rf "outputs/env_docker/${repo}" || true

  # Trajectories (full + SFT + SFT index).
  local traj_root="${PR_TRAJ_ROOT:-outputs/traj}"
  rm -f "${traj_root}/pr_new_commit_better_full_traj/${repo}.jsonl" || true
  rm -f "${traj_root}/pr_new_commit_better_only_context/${repo}.jsonl" || true
  rm -f "${traj_root}/pr_new_commit_better_only_context/_index/${repo}.jsonl" || true
  rm -f "${traj_root}/pr_new_commit_better_full_traj/${repo}.shard"*.jsonl(N) 2>/dev/null || true
  rm -f "${traj_root}/pr_new_commit_better_only_context/${repo}.shard"*.jsonl(N) 2>/dev/null || true
  rm -f "${traj_root}/pr_new_commit_better_only_context/_index/${repo}.shard"*.jsonl(N) 2>/dev/null || true

  # Repo-specific logs (best-effort).
  # NOTE: Do not delete per-repo logs here. This function can be called while
  # `process_repo` is already piping output through `tee` into pr_pipeline_${repo}.log.
  # Removing the file mid-run unlinks it and makes it look like the pipeline
  # "stopped logging" (even though the process is still running).
  # If you want to purge old logs, delete them before launching the pipeline.

  # Docker cleanup: remove repo-local containers/images, then prune BuildKit cache.
  # NOTE: Docker build cache is global to the daemon; we can't reliably scope it to a single repo.
  if command -v docker >/dev/null 2>&1; then
    local repo_lc="${repo:l}"
    local repo_comp
    repo_comp="$(docker_repo_component_for_key "${repo}")"

    # If a Docker Hub namespace is configured for this run, also clean those tags locally.
    local ns="${PR_DOCKERHUB_NAMESPACE:-${DOCKERHUB_NAMESPACE:-${DOCKERHUB_USERNAME:-}}}"
    local suffix="${PR_DOCKERHUB_SUFFIX:--final}"
    local dockerhub_repo=""
    [[ -n "${ns}" ]] && dockerhub_repo="${ns}/${repo_comp}${suffix}"

    # Stop/remove any lingering containers whose image/name indicates this repo.
    local cid cimg cname
    while read -r cid cimg cname; do
      [[ -z "${cid}" ]] && continue
      if [[ "${cimg}" == local/${repo_lc}_* || "${cimg}" == local/${repo_comp}_* || "${cimg}" == local/${repo}_* || "${cimg}" == local/${repo_lc}_env:* || "${cimg}" == r2egym-${repo_lc}-*-quarter-env:* || "${cname}" == *"${repo_lc}"* || "${cname}" == *"${repo}"* ]]; then
        docker rm -f "${cid}" >/dev/null 2>&1 || true
      fi
    done < <(docker ps -a --format '{{.ID}} {{.Image}} {{.Names}}' 2>/dev/null || true)

    # Remove images for this repo:
    # - local/<repo>_* aliases (final images)
    # - local/<repo>_env:<profile> (env-profile images used by --use-env-profile-image)
    # - r2egym-<repo>-<profile>-quarter-env (quarter env images)
    # - optionally <dockerhub_repo>:<commit> (if configured)
    local img
    local -a imgs_to_rm=()
    while read -r img; do
      [[ -z "${img}" || "${img}" == "<none>:<none>" ]] && continue
      if [[ "${img}" == local/${repo_lc}_* || "${img}" == local/${repo_comp}_* || "${img}" == local/${repo}_* || "${img}" == local/${repo_lc}_env:* || "${img}" == r2egym-${repo_lc}-*-quarter-env:* ]]; then
        imgs_to_rm+=("${img}")
        continue
      fi
      if [[ -n "${dockerhub_repo}" && "${img}" == ${dockerhub_repo}:* ]]; then
        imgs_to_rm+=("${img}")
        continue
      fi
    done < <(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | sort -u || true)

    if (( ${#imgs_to_rm[@]} > 0 )); then
      docker rmi -f "${imgs_to_rm[@]}" >/dev/null 2>&1 || true
      echo "[docker] repo=${repo}: removed ${#imgs_to_rm[@]} local images"
    fi

    # Prune BuildKit cache (global).
    local -i rc=0
    if command -v flock >/dev/null 2>&1; then
      flock /tmp/swe_next2_docker_maintenance.lock -c "docker builder prune -af >/dev/null 2>&1"
      rc=$?
      if (( rc != 0 )); then
        flock /tmp/swe_next2_docker_maintenance.lock -c "docker buildx prune -af >/dev/null 2>&1" || true
      fi
    else
      docker builder prune -af >/dev/null 2>&1
      rc=$?
      if (( rc != 0 )); then
        docker buildx prune -af >/dev/null 2>&1 || true
      fi
    fi
    echo "[docker] repo=${repo}: pruned BuildKit cache (global)"
  fi
}

_run_docker_maintenance_locked() {
  # FIX: prevent concurrent prune/buildkit operations across repos
  [[ "${PR_DOCKER_MAINTENANCE:-1}" == "1" ]] || return 0
  local script="${CODE_ROOT}/scripts/docker_maintenance.py"
  [[ -f "${script}" ]] || return 0
  if command -v flock >/dev/null 2>&1; then
    flock /tmp/swe_next2_docker_maintenance.lock -c "python '${script}' >/dev/null 2>&1 || true"
  else
    python "${script}" >/dev/null 2>&1 || true
  fi
  return 0
}

_prune_build_cache_after_repo_locked() {
  # Best-effort: prune Docker BuildKit cache after a repo fully completes.
  #
  # NOTE: Docker build cache is global to the daemon; we can't reliably map cache
  # entries to a specific repo without heavier isolation. This therefore prunes
  # *reclaimable* build cache globally (safe for correctness; impacts build speed).
  local repo="$1"
  [[ "${PR_PRUNE_BUILD_CACHE_AFTER_REPO:-1}" == "1" ]] || return 0

  if ! command -v docker >/dev/null 2>&1; then
    echo "[cache] repo=${repo}: docker not found; skipping build cache prune"
    return 0
  fi

  local -i rc=0
  if command -v flock >/dev/null 2>&1; then
    flock /tmp/swe_next2_docker_maintenance.lock -c "docker builder prune -af >/dev/null 2>&1"
    rc=$?
    if (( rc != 0 )); then
      flock /tmp/swe_next2_docker_maintenance.lock -c "docker buildx prune -af >/dev/null 2>&1" || true
    fi
  else
    docker builder prune -af >/dev/null 2>&1
    rc=$?
    if (( rc != 0 )); then
      docker buildx prune -af >/dev/null 2>&1 || true
    fi
  fi
  echo "[cache] repo=${repo}: pruned docker build cache"
  return 0
}

# 8. 单仓库内步骤串行；仓库之间可选并行
process_repo() {
  local repo="$1"
  local LOG_ROOT="outputs/logs"
  mkdir -p "${LOG_ROOT}"
  local LOG_FILE="${LOG_ROOT}/pr_pipeline_${repo}.log"

  # Prevent accidentally running the same repo pipeline concurrently from the same run root.
  # This avoids duplicate --clean-cache runs clobbering each other and producing confusing logs.
  if command -v flock >/dev/null 2>&1; then
    local safe_run_root="${RUN_ROOT//[^A-Za-z0-9_.-]/_}"
    local lock_path="/tmp/swe_next2_pr_pipeline_${safe_run_root}_${repo}.lock"
    local lock_fd
    exec {lock_fd}>"${lock_path}"
    if ! flock -n "${lock_fd}"; then
      echo "[warn] repo pipeline already running (lock busy): repo=${repo} lock=${lock_path}" >&2
      return 0
    fi
  fi

  # FIX: declare locals to avoid global pollution (especially in serial mode)
  local repo_slug origin_url slug
  local repo_start repo_end total_secs
  local clean_cache_start clean_cache_end clean_cache_secs
  local step1_start step1_end step1_secs
  local step2_start step2_end step2_secs
  local step2a_start step2a_end step2a_secs
  local step2b_start step2b_end step2b_secs
  local -i step2b_ok=1
  local step3_start step3_end step3_secs
  local step5_start step5_end step5_secs
  local step6_start step6_end step6_secs
  local step6_build_images_start step6_build_images_end step6_build_images_secs
  local step6_recipe_dataset_start step6_recipe_dataset_end step6_recipe_dataset_secs
  local step6_traj_start step6_traj_end step6_traj_secs
  local step6_cleanup_start step6_cleanup_end step6_cleanup_secs

  {
    echo "=============================="
    echo "Processing repo: ${repo}"
    echo "=============================="

    repo_slug="$(repo_slug_for_key "${repo}")"
    if [[ -z "${repo_slug}" && -e "${UPSTREAM_ROOT}/${repo}/.git" ]]; then
      origin_url="$(git -C "${UPSTREAM_ROOT}/${repo}" config --get remote.origin.url 2>/dev/null || true)"
      repo_slug="$(normalize_github_origin "${origin_url}")"
    fi
    [[ -z "${repo_slug}" ]] && repo_slug="${repo}"

    repo_start=$(date +%s)

    # Resume/skip logic:
    # - We previously skipped the whole repo when a non-empty exec summary exists.
    #   That makes it look like the runner "moves on after exec_summary", and can
    #   prevent finishing repo_datasets/traj after an interrupted run.
    # - Now we only skip when *both* exec summary and requested traj outputs exist.
    #   If exec summary exists but traj is missing, we resume from post-processing
    #   (syn issues / recipe dataset / traj) provided required inputs are present.
    local SUMMARY_PATH="outputs/exec_summaries/${repo}_exec_summary.jsonl"
    local DS_PATH="outputs/repo_datasets/${repo}_pr.jsonl"
    local traj_root="${PR_TRAJ_ROOT:-outputs/traj}"
    local TRAJ_FULL_PATH="${traj_root}/pr_new_commit_better_full_traj/${repo}.jsonl"
    local TRAJ_SFT_PATH="${traj_root}/pr_new_commit_better_only_context/${repo}.jsonl"
    local _pre_gen_traj="${PR_GEN_TRAJ:-1}"
    local _pre_gen_sft="${PR_GEN_SFT_TRAJ:-1}"

    local -i _traj_present=0
    if [[ -s "${TRAJ_FULL_PATH}" ]]; then
      if [[ "${_pre_gen_sft}" == "1" ]]; then
        [[ -s "${TRAJ_SFT_PATH}" ]] && _traj_present=1
      else
        _traj_present=1
      fi
    fi

    local -i _has_repo_snapshots=0
    if [[ -d "outputs/repos/${repo}" ]]; then
      _has_repo_snapshots=1
    else
      local -a _legacy_commit_dirs=("outputs/repos/${repo}_"*(N))
      (( ${#_legacy_commit_dirs[@]} > 0 )) && _has_repo_snapshots=1
    fi

    # When resuming from an existing exec summary, ensure we still have enough
    # per-commit metadata to generate syn_issue/recipe datasets (otherwise traj
    # will never be generated and we'd just "finish" the repo early again).
    local -i _has_any_postproc_inputs=0
    if [[ -s "${SUMMARY_PATH}" ]] && grep -q '"exec_type": "NEW_COMMIT_BETTER"' "${SUMMARY_PATH}" 2>/dev/null; then
      _has_any_postproc_inputs=$(
        PR_TRAJ_MAX_PER_REPO="${PR_TRAJ_MAX_PER_REPO:-0}" python - "${repo}" "${SUMMARY_PATH}" <<'PY'
import json
import os
import sys
from pathlib import Path

repo = sys.argv[1]
summary = Path(sys.argv[2])
max_k = 0
try:
    max_k = int(os.environ.get("PR_TRAJ_MAX_PER_REPO", "0") or "0")
except Exception:
    max_k = 0

commits = []
for line in summary.read_text(encoding="utf-8", errors="ignore").splitlines():
    if not line.strip():
        continue
    try:
        o = json.loads(line)
    except Exception:
        continue
    if o.get("exec_type") != "NEW_COMMIT_BETTER":
        continue
    ch = o.get("new_commit_hash")
    if isinstance(ch, str) and ch:
        commits.append(ch)

seen = set()
uniq = []
for c in commits:
    if c in seen:
        continue
    seen.add(c)
    uniq.append(c)

if max_k and max_k > 0:
    uniq = uniq[:max_k]

def dir_for(commit: str) -> Path | None:
    p = Path("outputs") / "repos" / repo / f"{repo}_{commit}"
    if p.is_dir():
        return p
    p = Path("outputs") / "repos" / f"{repo}_{commit}"
    if p.is_dir():
        return p
    return None

required = {"parsed_commit.json", "expected_test_output.json", "Dockerfile", "execution_result.json"}
for c in uniq:
    d = dir_for(c)
    if not d:
        continue
    if all((d / f).is_file() and (d / f).stat().st_size > 0 for f in required):
        print("1")
        raise SystemExit(0)

print("0")
PY
      )
      [[ "${_has_any_postproc_inputs}" != "1" ]] && _has_any_postproc_inputs=0
    fi

    local -i SKIP_TO_POSTPROC=0
    local -i FORCE_POSTPROC_ONLY=0
    if (( CLEAN_CACHE == 0 )) && [[ "${PR_SKIP_EXISTING_EXEC_SUMMARIES:-1}" == "1" ]] && [[ -s "${SUMMARY_PATH}" ]]; then
      if [[ "${_pre_gen_traj}" != "1" ]]; then
        # Pre-traj mode: we still want a fully usable pr.jsonl, but we can skip
        # if it's already present alongside the summary.
        if [[ -s "${DS_PATH}" ]] && (( _has_repo_snapshots == 1 )) && (( _has_any_postproc_inputs == 1 )); then
          echo "[skip] exec summary exists (PR_GEN_TRAJ=0): ${SUMMARY_PATH}"
          return 0
        fi
        echo "[resume] exec summary exists (PR_GEN_TRAJ=0): rebuilding post-processing outputs for ${repo}"
        FORCE_POSTPROC_ONLY=1
      fi
      if (( _traj_present == 1 )); then
        echo "[skip] exec summary + traj already exist: ${SUMMARY_PATH} + ${TRAJ_FULL_PATH}"
        return 0
      fi
      if [[ -s "${DS_PATH}" ]] && (( _has_repo_snapshots == 1 )) && (( _has_any_postproc_inputs == 1 )); then
        echo "[resume] exec summary exists but traj missing; resuming from post-processing/traj for ${repo}"
        SKIP_TO_POSTPROC=1
      else
        echo "[info] exec summary exists but required inputs missing (dataset/snapshots); re-running extract for ${repo}"
      fi
    fi

    local -i SKIP_STEP1=0
    local -i SKIP_STEP2=0
    local -i SKIP_STEP3=0
    local -i SKIP_STEP4=0
    local -i SKIP_STEP5=0
    if (( SKIP_TO_POSTPROC == 1 )); then
      SKIP_STEP1=1
      SKIP_STEP2=1
      SKIP_STEP3=1
      SKIP_STEP4=1
      SKIP_STEP5=1
    fi
    if (( FORCE_POSTPROC_ONLY == 1 )); then
      SKIP_STEP1=1
      SKIP_STEP2=1
      SKIP_STEP5=1
    fi

    clean_cache_secs=0
    if (( CLEAN_CACHE == 1 )); then
      clean_cache_start=$(date +%s)
      clean_repo_cache "${repo}"
      clean_cache_end=$(date +%s)
      clean_cache_secs=$(( clean_cache_end - clean_cache_start ))
    fi

    step1_secs=0
    step2_secs=0
    step2a_secs=0
    step2b_secs=0
    step3_secs=0
    step5_secs=0
    step6_secs=0
    step6_build_images_secs=0
    step6_recipe_dataset_secs=0
    step6_traj_secs=0
    step6_cleanup_secs=0

    # 6.1 store_repo_prs
    local -a MAX_PRS_ARG=()
    local PR_MAX_PRS_PER_REPO_DEFAULT=0
    local PR_MAX_PRS_PER_REPO_VALUE="${PR_MAX_PRS_PER_REPO:-$PR_MAX_PRS_PER_REPO_DEFAULT}"
    if [[ "${PR_MAX_PRS_PER_REPO_VALUE}" != "0" ]]; then
      MAX_PRS_ARG=(--max_prs "${PR_MAX_PRS_PER_REPO_VALUE}")
    fi

    if (( SKIP_STEP1 == 1 )); then
      echo "[resume] Step 6.1 (store_repo_prs) skipped for ${repo}"
      step1_secs=0
    else
      step1_start=$(date +%s)
      if ! python "${CODE_ROOT}/src/swenext/repo_analysis/store_repo_prs.py" \
        --repo_name "${repo}" \
        --state closed \
        --require_test_changes True \
        "${MAX_PRS_ARG[@]}"; then
        echo "[WARN] Step 6.1 (store_repo_prs) failed for ${repo}, continuing." >&2
      fi
      step1_end=$(date +%s)
      step1_secs=$(( step1_end - step1_start ))
    fi

    # 6.2 env profiles + testextract
    if (( SKIP_STEP2 == 1 )); then
      echo "[resume] Step 6.2 (env profiles + repo_testextract_pr) skipped for ${repo}"
      step2_secs=0
      step2a_secs=0
      step2b_secs=0
      step2b_ok=1
    else
      step2_start=$(date +%s)

      step2a_start=$(date +%s)
      local PR_GEN_ENV_PROFILES_VALUE="${PR_GEN_ENV_PROFILES:-1}"
      local PR_REBUILD_ENV_PROFILES_VALUE="${PR_REBUILD_ENV_PROFILES:-0}"
      local ENV_PROFILE_PATH="outputs/env_profiles/${repo}_env_profiles.json"

      if [[ "${PR_GEN_ENV_PROFILES_VALUE}" != "1" ]]; then
        echo "[info] PR_GEN_ENV_PROFILES=0, skipping env profile generation for ${repo}"
      elif [[ "${PR_REBUILD_ENV_PROFILES_VALUE}" != "1" ]] && [[ -s "${ENV_PROFILE_PATH}" ]]; then
        echo "[info] env profile already exists, skipping: ${ENV_PROFILE_PATH}"
      elif ! python - "${repo}" <<'PY'
import sys
from swenext.repo_analysis.generate_env_profiles import generate_env_profiles_for_repo
from swenext.repo_analysis.repo_analysis_args import RepoName

key = (sys.argv[1] or "").strip()
if not key:
    raise SystemExit(0)

try:
    repo_name = RepoName(key)
except Exception:
    raise SystemExit(0)

generate_env_profiles_for_repo(repo_name)
PY
      then
        echo "[WARN] Step 6.2a (generate_env_profiles_for_repo) failed for ${repo}, continuing." >&2
      fi
      step2a_end=$(date +%s)
      step2a_secs=$(( step2a_end - step2a_start ))

      local PR_MAX_COMMITS_PER_REPO_DEFAULT=0
      local PR_MAX_COMMITS_PER_REPO_VALUE="${PR_MAX_COMMITS_PER_REPO:-$PR_MAX_COMMITS_PER_REPO_DEFAULT}"
      local -a MAX_COMMITS_ARG=()
      if [[ "${PR_MAX_COMMITS_PER_REPO_VALUE}" != "0" ]]; then
        MAX_COMMITS_ARG=(--N "${PR_MAX_COMMITS_PER_REPO_VALUE}")
      fi

      local PR_SHRINK_REPOS_VALUE="${PR_SHRINK_REPOS:-1}"
      local SHRINK_FLAG="False"
      case "${PR_SHRINK_REPOS_VALUE:l}" in
        1|true|yes) SHRINK_FLAG="True" ;;
        *) SHRINK_FLAG="False" ;;
      esac

      local -i _repo_parallel=1
      _repo_parallel=${PR_PIPELINE_MAX_PARALLEL:-4}
      local -i PR_N_CPUS_DEFAULT=7
      local -i PR_N_CPUS_DOCKER_DEFAULT=10
      # When running repos sequentially, use more CPU per repo by default to avoid
      # leaving cores idle; cap to keep Docker/test runs reasonable.
      if (( _repo_parallel <= 1 )); then
        local -i _host_cpus=0
        if command -v nproc >/dev/null 2>&1; then
          _host_cpus=$(nproc 2>/dev/null || echo 0)
        fi
        if (( _host_cpus > 0 )); then
          local -i _n=$(( _host_cpus - 2 ))
          (( _n < 7 )) && _n=7
          (( _n > 16 )) && _n=16
          PR_N_CPUS_DEFAULT=${_n}

          local -i _d=$(( _host_cpus - 1 ))
          (( _d < 10 )) && _d=10
          (( _d > 24 )) && _d=24
          PR_N_CPUS_DOCKER_DEFAULT=${_d}
        fi
      fi
      if (( _repo_parallel >= 4 )); then
        PR_N_CPUS_DEFAULT=4
        PR_N_CPUS_DOCKER_DEFAULT=6
      elif (( _repo_parallel >= 2 )); then
        PR_N_CPUS_DEFAULT=6
        PR_N_CPUS_DOCKER_DEFAULT=8
      fi
      local PR_N_CPUS_VALUE="${PR_N_CPUS:-$PR_N_CPUS_DEFAULT}"
      local PR_N_CPUS_DOCKER_VALUE="${PR_N_CPUS_DOCKER:-$PR_N_CPUS_DOCKER_DEFAULT}"

      local PR_BUILD_DOCKERS_IN_EXTRACT_VALUE="${PR_BUILD_DOCKERS_IN_EXTRACT:-0}"
      local BUILD_DOCKERS_FLAG="False"
      [[ "${PR_BUILD_DOCKERS_IN_EXTRACT_VALUE}" == "1" ]] && BUILD_DOCKERS_FLAG="True"

      step2b_start=$(date +%s)
      local -i _skip_env_profile_gen_default=0
      [[ "${PR_GEN_ENV_PROFILES_VALUE}" != "1" ]] && _skip_env_profile_gen_default=1
      step2b_ok=1

      if ! R2EGYM_SKIP_ENV_PROFILE_GENERATION="${R2EGYM_SKIP_ENV_PROFILE_GENERATION:-${_skip_env_profile_gen_default}}" \
        python "${CODE_ROOT}/src/swenext/repo_analysis/repo_testextract_pr.py" \
          --repo_name "${repo}" \
          --n_cpus "${PR_N_CPUS_VALUE}" \
          --n_cpus_docker "${PR_N_CPUS_DOCKER_VALUE}" \
          "${MAX_COMMITS_ARG[@]}" \
          --shrink_repo_dirs "${SHRINK_FLAG}" \
          --build_dockers "${BUILD_DOCKERS_FLAG}"; then
        echo "[WARN] Step 6.2b (repo_testextract_pr) failed for ${repo}, continuing." >&2
        step2b_ok=0
      fi
	    step2b_end=$(date +%s)
	    step2b_secs=$(( step2b_end - step2b_start ))

	    step2_end=$(date +%s)
	    step2_secs=$(( step2_end - step2_start ))

	    # Generate synthetic issues before building the pr.jsonl dataset, so
	    # problem_statement is populated (NEW_COMMIT_BETTER only).
	    local PR_SYN_ISSUE_POSTHOC_VALUE="${PR_SYN_ISSUE_POSTHOC:-0}"
	    local -i SYN_ISSUE_PRE_DATASET_DONE=0
	    if [[ "${PR_SYN_ISSUE_POSTHOC_VALUE}" == "1" ]]; then
	      local -a SYN_MAX_K_ARGS=()
	      local PR_TRAJ_MAX_PER_REPO_VALUE_SYN="${PR_TRAJ_MAX_PER_REPO:-0}"
	      [[ "${PR_TRAJ_MAX_PER_REPO_VALUE_SYN}" != "0" ]] && SYN_MAX_K_ARGS=(--max-k "${PR_TRAJ_MAX_PER_REPO_VALUE_SYN}")
	      if ! python "${CODE_ROOT}/scripts/generate_syn_issues_from_exec_summary.py" \
	        --repo-name "${repo}" \
	        --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl" \
	        --model-name "${R2EGYM_SYN_ISSUE_MODEL_NAME:-gpt-5-mini}" \
	        "${SYN_MAX_K_ARGS[@]}"; then
	        if [[ "${PR_REQUIRE_PROBLEM_STATEMENT:-1}" == "1" ]]; then
	          echo "[error] Pre-dataset syn issue generation failed for ${repo} (PR_REQUIRE_PROBLEM_STATEMENT=1)." >&2
	          return 1
	        fi
	        echo "[WARN] Pre-dataset syn issue generation failed for ${repo}; problem_statement may be BLANK." >&2
	      else
	        SYN_ISSUE_PRE_DATASET_DONE=1
	      fi
	    fi

	    # FIX: docker maintenance locked (avoid concurrent prune/buildkit issues)
	    _run_docker_maintenance_locked || true
	    fi

    # 6.3 build dataset
	    if (( SKIP_STEP3 == 1 )); then
	      echo "[resume] Step 6.3 (build_black_pr_dataset) skipped for ${repo}"
	      step3_secs=0
	    else
	      # If we skipped extraction (e.g., PR_GEN_TRAJ=0 resume mode), we may not have
	      # run the pre-dataset syn issue generation yet. Ensure it's done before
	      # building pr.jsonl so problem_statement is populated.
	      if (( SYN_ISSUE_PRE_DATASET_DONE != 1 )) && [[ "${PR_SYN_ISSUE_POSTHOC:-0}" == "1" ]]; then
	        local -a SYN_MAX_K_ARGS=()
	        local PR_TRAJ_MAX_PER_REPO_VALUE_SYN="${PR_TRAJ_MAX_PER_REPO:-0}"
	        [[ "${PR_TRAJ_MAX_PER_REPO_VALUE_SYN}" != "0" ]] && SYN_MAX_K_ARGS=(--max-k "${PR_TRAJ_MAX_PER_REPO_VALUE_SYN}")
	        if ! python "${CODE_ROOT}/scripts/generate_syn_issues_from_exec_summary.py" \
	          --repo-name "${repo}" \
	          --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl" \
	          --model-name "${R2EGYM_SYN_ISSUE_MODEL_NAME:-gpt-5-mini}" \
	          "${SYN_MAX_K_ARGS[@]}"; then
	          if [[ "${PR_REQUIRE_PROBLEM_STATEMENT:-1}" == "1" ]]; then
	            echo "[error] Pre-dataset syn issue generation (resume) failed for ${repo} (PR_REQUIRE_PROBLEM_STATEMENT=1)." >&2
	            return 1
	          fi
	          echo "[WARN] Pre-dataset syn issue generation (resume) failed for ${repo}; problem_statement may be BLANK." >&2
	        fi
	      fi
	      step3_start=$(date +%s)
	      if ! python "${CODE_ROOT}/src/swenext/repo_analysis/build_black_pr_dataset.py" \
	        --repo_name "${repo}" \
	        --commit_data_dir "outputs/commit_data_pr/${repo}" \
        --repos_dir "outputs/repos" \
        --output_path "outputs/repo_datasets/${repo}_pr.jsonl" \
        --swebench_format True; then
        echo "[WARN] Step 6.3 (build_black_pr_dataset) failed for ${repo}, continuing." >&2
      fi
      step3_end=$(date +%s)
      step3_secs=$(( step3_end - step3_start ))

      # 6.3a Embed env profile dockerfile next to `dockerfile` for this repo dataset
      if [[ "${PR_EMBED_ENV_PROFILE_FIELDS:-0}" == "1" ]]; then
        if ! python "${CODE_ROOT}/scripts/embed_env_profile_dockerfile_repo_datasets.py" \
          --repo-datasets-dir "outputs/repo_datasets" \
          --env-docker-dir "outputs/env_docker" \
          --repo-key "${repo}"; then
          echo "[WARN] Step 6.3a (embed env_profile_dockerfile) failed for ${repo}, continuing." >&2
        fi
      fi
    fi

    # 6.4 lite preview (best-effort)  -- FIX: wrap to avoid aborting repo on errors
    if (( SKIP_STEP4 == 1 )); then
      true
    elif ! python - "${repo}" <<'PY'
import sys
from pathlib import Path

repo = sys.argv[1]
root = Path("outputs")
ds_path = root / "repo_datasets" / f"{repo}_pr.jsonl"
if not ds_path.exists() or ds_path.stat().st_size == 0:
    raise SystemExit(0)

lines = []
with ds_path.open("r", encoding="utf-8", errors="ignore") as f:
    for i, line in enumerate(f, start=1):
        if i <= 10:
            lines.append(line)
        else:
            break

lite_path = root / "repo_datasets" / f"{repo}_pr_lite.jsonl"
lite_path.parent.mkdir(parents=True, exist_ok=True)
with lite_path.open("w", encoding="utf-8") as lf:
    lf.writelines(lines)
print(f"Wrote lite preview to {lite_path}")
PY
	    then
	      echo "[WARN] Step 6.4 (lite preview) failed for ${repo}, continuing." >&2
	    fi

	    # 6.5 exec summary
	    if (( SKIP_STEP5 == 1 )); then
	      echo "[resume] Step 6.5 (summarize_commit_exec_types) skipped for ${repo}"
	      step5_secs=0
    else
      step5_start=$(date +%s)
      if ! python "${CODE_ROOT}/scripts/summarize_commit_exec_types.py" \
        --repo_name "${repo}" \
        --output_dir "outputs/exec_summaries"; then
        echo "[WARN] Step 6.5 (summarize_commit_exec_types) failed for ${repo}, skipping summary." >&2
      fi
      step5_end=$(date +%s)
      step5_secs=$(( step5_end - step5_start ))
    fi

    # 6.5 (post) finalize per-repo dataset JSONL so it is ready for release:
    # - docker_image points to Docker Hub (not local/)
    # - NEW_COMMIT_BETTER rows have non-BLANK problem_statement
    if [[ "${PR_FINALIZE_REPO_PR_JSONL:-1}" == "1" ]]; then
      local -a FINALIZE_ARGS=(--repo-name "${repo}")
      if [[ "${PR_UPDATE_DATASET_DOCKER_IMAGE_TAGS:-1}" == "1" ]]; then
        FINALIZE_ARGS+=(--rewrite-docker-image)
      else
        FINALIZE_ARGS+=(--no-rewrite-docker-image)
      fi
      if [[ "${PR_REQUIRE_HUB_DOCKER_IMAGE:-1}" == "1" ]]; then
        FINALIZE_ARGS+=(--require-hub-docker-image)
      else
        FINALIZE_ARGS+=(--no-require-hub-docker-image)
      fi
      if [[ "${PR_REQUIRE_PROBLEM_STATEMENT:-1}" == "1" ]]; then
        FINALIZE_ARGS+=(--require-problem-statement)
      else
        FINALIZE_ARGS+=(--no-require-problem-statement)
      fi
      if ! python "${CODE_ROOT}/scripts/finalize_repo_pr_jsonl.py" "${FINALIZE_ARGS[@]}"; then
        echo "[error] Failed to finalize outputs/repo_datasets/${repo}_pr.jsonl for ${repo}." >&2
        return 1
      fi
    fi

		    # 6.5a Build quarter-env recipe dataset early (right after dataset+summary),
		    # so it's available even if traj generation fails later.
		    local RECIPE_DATASET=""
	    if [[ "${PR_TRAJ_ENV_MODE:-quarter_env}" == "quarter_env" ]]; then
	      RECIPE_DATASET="outputs/repo_datasets/${repo}_pr_new_commit_better_recipes.jsonl"
	      local PR_TRAJ_MAX_PER_REPO_VALUE_EARLY="${PR_TRAJ_MAX_PER_REPO:-0}"
	      local -a RECIPE_MAX_K_ARGS=()
	      [[ "${PR_TRAJ_MAX_PER_REPO_VALUE_EARLY}" != "0" ]] && RECIPE_MAX_K_ARGS=(--max-k "${PR_TRAJ_MAX_PER_REPO_VALUE_EARLY}")
	      step6_recipe_dataset_start=$(date +%s)
	      if ! python "${CODE_ROOT}/scripts/build_pr_new_commit_better_recipe_dataset.py" \
	        --repo-name "${repo}" \
	        --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl" \
	        --output-path "${RECIPE_DATASET}" \
	        "${RECIPE_MAX_K_ARGS[@]}"; then
	        echo "[WARN] Step 6.5a (build recipe dataset) failed for ${repo}, continuing." >&2
	      fi
	      step6_recipe_dataset_end=$(date +%s)
	      step6_recipe_dataset_secs=$(( step6_recipe_dataset_secs + step6_recipe_dataset_end - step6_recipe_dataset_start ))
	    fi

	    # 6.5b (optional, global) rebuild monolithic NEW_COMMIT_BETTER dataset
	    #
	    # This keeps outputs/all_new_commit_better_pr.jsonl up-to-date as a
	    # self-contained dataset (inline meta + parsed_commit_content) that can
	    # be used later to regenerate trajectories without needing per-repo files.
	    #
	    # Multiple repos may reach this point in parallel; guard the rebuild
	    # with flock so only one process rewrites the file at a time.
	    local PR_BUILD_ALL_NEW_COMMIT_DATASET_VALUE="${PR_BUILD_ALL_NEW_COMMIT_DATASET:-1}"
	    if [[ "${PR_BUILD_ALL_NEW_COMMIT_DATASET_VALUE}" == "1" ]]; then
	      if command -v flock >/dev/null 2>&1; then
	        flock /tmp/swe_next2_all_new_commit_better_pr.lock -c "
	          python \"${CODE_ROOT}/scripts/build_new_commit_better_pr_jsonl.py\" \
	            --repo-datasets-dir \"outputs/repo_datasets\" \
	            --exec-summaries-dir \"outputs/exec_summaries\" \
	            --env-docker-dir \"outputs/env_docker\" \
	            --output-path \"outputs/all_new_commit_better_pr.jsonl\" \
	            >/dev/null 2>&1 || true
	        "
	      else
	        python "${CODE_ROOT}/scripts/build_new_commit_better_pr_jsonl.py" \
	          --repo-datasets-dir "outputs/repo_datasets" \
	          --exec-summaries-dir "outputs/exec_summaries" \
	          --env-docker-dir "outputs/env_docker" \
	          --output-path "outputs/all_new_commit_better_pr.jsonl" \
	          >/dev/null 2>&1 || true
	      fi
	    fi

	    # 6.6 trajectories / images (unchanged logic below except robustness fixes kept)
	    step6_start=$(date +%s)

    local PR_GEN_TRAJ_VALUE="${PR_GEN_TRAJ:-1}"
    local PR_GEN_SFT_TRAJ_VALUE="${PR_GEN_SFT_TRAJ:-1}"
    local PR_TRAJ_MAX_PER_REPO_VALUE="${PR_TRAJ_MAX_PER_REPO:-0}"
    local -a MAX_K_ARGS=()
    [[ "${PR_TRAJ_MAX_PER_REPO_VALUE}" != "0" ]] && MAX_K_ARGS=(--max-k "${PR_TRAJ_MAX_PER_REPO_VALUE}")

	    local PR_TRAJ_REBUILD_MISSING_VALUE="${PR_TRAJ_REBUILD_MISSING:-0}"
	    local PR_TRAJ_LLM_NAME_VALUE="${PR_TRAJ_LLM_NAME:-gpt-5-mini}"
	    local PR_TRAJ_PUSH_AFTER_EACH_VALUE="${PR_TRAJ_PUSH_AFTER_EACH:-0}"
	    local PR_BUILD_IMAGES_VALUE="${PR_BUILD_IMAGES:-1}"
	    local PR_PUSH_IMAGES_VALUE="${PR_PUSH_IMAGES:-1}"

	    local PR_DOCKERHUB_NAMESPACE_VALUE="${PR_DOCKERHUB_NAMESPACE:-${DOCKERHUB_NAMESPACE:-${DOCKERHUB_USERNAME:-}}}"
	    local PR_DOCKERHUB_SUFFIX_VALUE="${PR_DOCKERHUB_SUFFIX:--final}"
		    local PR_IMAGE_MAX_PER_REPO_VALUE="${PR_IMAGE_MAX_PER_REPO:-$PR_TRAJ_MAX_PER_REPO_VALUE}"
		    local PR_TRAJ_ENV_MODE_VALUE="${PR_TRAJ_ENV_MODE:-quarter_env}"
		    local -i traj_attempted=0
		    local -i traj_ok=1
		    local -i has_new_commit_better=0
		    if [[ -s "outputs/exec_summaries/${repo}_exec_summary.jsonl" ]] && grep -q '"exec_type": "NEW_COMMIT_BETTER"' "outputs/exec_summaries/${repo}_exec_summary.jsonl" 2>/dev/null; then
		      has_new_commit_better=1
		    fi

    local DOCKERHUB_REPO=""
    if [[ -n "${PR_DOCKERHUB_NAMESPACE_VALUE}" ]]; then
      local repo_comp
      repo_comp="$(docker_repo_component_for_key "${repo}")"
      DOCKERHUB_REPO="${PR_DOCKERHUB_NAMESPACE_VALUE}/${repo_comp}${PR_DOCKERHUB_SUFFIX_VALUE}"
    fi

    if [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "portable_dockerfile" ]] && [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]] && [[ ${+PR_TRAJ_PUSH_AFTER_EACH} -eq 0 ]]; then
      PR_TRAJ_PUSH_AFTER_EACH_VALUE="1"
    fi

    if [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "final_image" ]]; then
      if [[ "${PR_BUILD_IMAGES_VALUE}" == "1" ]]; then
        if [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]]; then
          local -i pr_buildable_images=0
          pr_buildable_images="$(REPO_NAME="${repo}" PR_IMAGE_MAX_PER_REPO_VALUE="${PR_IMAGE_MAX_PER_REPO_VALUE}" python - <<'PY'
import json
import os
from pathlib import Path

repo = os.environ.get("REPO_NAME", "")
max_k_raw = os.environ.get("PR_IMAGE_MAX_PER_REPO_VALUE", "0")
exec_summary = Path("outputs") / "exec_summaries" / f"{repo}_exec_summary.jsonl"

if not exec_summary.is_file():
    print(0)
    raise SystemExit

commits = []
for line in exec_summary.read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    try:
        r = json.loads(line)
    except Exception:
        continue
    if r.get("exec_type") != "NEW_COMMIT_BETTER":
        continue
    c = r.get("new_commit_hash")
    if isinstance(c, str) and c:
        commits.append(c)

seen = set()
filtered = []
for c in commits:
    if c in seen:
        continue
    seen.add(c)
    filtered.append(c)
commits = filtered
try:
    max_k = int(max_k_raw)
except Exception:
    max_k = 0
if max_k > 0:
    commits = commits[:max_k]

def _repo_dir(repo_name: str, commit_hash: str) -> Path | None:
    new_layout = Path("outputs") / "repos" / repo_name / f"{repo_name}_{commit_hash}"
    if new_layout.is_dir():
        return new_layout
    legacy = Path("outputs") / "repos" / f"{repo_name}_{commit_hash}"
    if legacy.is_dir():
        return legacy
    return None

buildable = 0
for c in commits:
    repo_dir = _repo_dir(repo, c)
    if repo_dir is None:
        continue
    if (repo_dir / "Dockerfile").is_file():
        buildable += 1

print(buildable)
PY
)"
          if (( pr_buildable_images <= 0 )); then
            echo "[WARN] No buildable final images found for ${repo}; disabling push to DockerHub to avoid empty repo." >&2
            PR_PUSH_IMAGES_VALUE="0"
          fi
        fi
        if [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]] && [[ -z "${PR_DOCKERHUB_NAMESPACE_VALUE}" ]]; then
          echo "[WARN] PR_PUSH_IMAGES=1 but Docker Hub namespace empty; set PR_DOCKERHUB_NAMESPACE/DOCKERHUB_NAMESPACE/DOCKERHUB_USERNAME or PR_PUSH_IMAGES=0." >&2
        fi
        if [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]] && { [[ -z "${DOCKERHUB_USERNAME:-}" ]] || [[ -z "${DOCKERHUB_TOKEN:-}" ]]; }; then
          echo "[error] PR_PUSH_IMAGES=1 requires DOCKERHUB_USERNAME and DOCKERHUB_TOKEN." >&2
          return 1
        fi

        local -a BUILD_PR_CMD
        BUILD_PR_CMD=(python "${CODE_ROOT}/scripts/build_and_push_final_images_from_quarter_env.py" build-pr
          --repo-name "${repo}"
          --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl"
        )
        [[ "${PR_IMAGE_MAX_PER_REPO_VALUE}" != "0" ]] && BUILD_PR_CMD+=(--max-k "${PR_IMAGE_MAX_PER_REPO_VALUE}")
        if [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]]; then
          BUILD_PR_CMD+=(--dockerhub-repo "${DOCKERHUB_REPO}" --push --keep-local-alias)
        else
          BUILD_PR_CMD+=(--no-push)
        fi

        step6_build_images_start=$(date +%s)
        if ! "${BUILD_PR_CMD[@]}"; then
          echo "[WARN] Step 6.6 (build-pr final images) failed for ${repo}, continuing." >&2
        fi
        step6_build_images_end=$(date +%s)
        step6_build_images_secs=$(( step6_build_images_secs + step6_build_images_end - step6_build_images_start ))
      else
        echo "[info] PR_BUILD_IMAGES=0, skipping final image build for ${repo}"
      fi
    elif [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "quarter_env" ]]; then
      echo "[info] PR_TRAJ_ENV_MODE=quarter_env: skipping per-commit final image build/push for ${repo}"
    elif [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "portable_dockerfile" ]]; then
      echo "[info] PR_TRAJ_ENV_MODE=portable_dockerfile: skipping per-commit final image build/push for ${repo}"
    else
      echo "[error] Unknown PR_TRAJ_ENV_MODE=${PR_TRAJ_ENV_MODE_VALUE}" >&2
      return 1
    fi

		    if [[ "${PR_GEN_TRAJ_VALUE}" == "1" ]]; then
		      if (( has_new_commit_better == 1 )); then
		        traj_attempted=1
		      else
		        traj_attempted=0
		      fi
		      local -a SFT_ARGS=()
		      if [[ "${PR_GEN_SFT_TRAJ_VALUE}" == "1" ]]; then
		        SFT_ARGS=(--sft-path "${PR_TRAJ_ROOT}/pr_new_commit_better_only_context/${repo}.jsonl" --write-sft)
		      else
        SFT_ARGS=(--no-write-sft)
      fi

      local -a PUSH_AFTER_ARGS=()
      if [[ "${PR_TRAJ_PUSH_AFTER_EACH_VALUE}" == "1" ]] && [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]] && [[ -n "${DOCKERHUB_REPO}" ]]; then
        PUSH_AFTER_ARGS=(--dockerhub-repo "${DOCKERHUB_REPO}" --push-after-each)
      fi
      local -a REBUILD_ARGS=()
      if [[ "${PR_TRAJ_REBUILD_MISSING_VALUE}" == "1" ]]; then
        REBUILD_ARGS=(--rebuild-missing-images)
      else
        REBUILD_ARGS=(--no-rebuild-missing-images)
      fi

      run_pr_traj_cmd() {
        local shards="${PR_TRAJ_NUM_SHARDS:-1}"
        if ! [[ "$shards" =~ ^[0-9]+$ ]]; then
          shards=1
        fi
        if (( shards <= 1 )); then
          "$@"
          return $?
        fi

        echo "[info] PR_TRAJ_NUM_SHARDS=${shards}: running trajectory generation in parallel shards for ${repo}"

        local -a cmd=("$@")
        local repo_name="" traj_path="" sft_path=""
        local write_sft=1
        local -i idx=1

        while (( idx <= ${#cmd[@]} )); do
          case "${cmd[idx]}" in
            --repo-name) repo_name="${cmd[idx+1]:-}"; idx=$(( idx + 2 )); continue ;;
            --traj-path) traj_path="${cmd[idx+1]:-}"; idx=$(( idx + 2 )); continue ;;
            --sft-path)  sft_path="${cmd[idx+1]:-}"; idx=$(( idx + 2 )); continue ;;
            --no-write-sft) write_sft=0; idx=$(( idx + 1 )); continue ;;
            --write-sft) write_sft=1; idx=$(( idx + 1 )); continue ;;
          esac
          idx=$(( idx + 1 ))
        done

        if [[ -z "${traj_path}" || -z "${repo_name}" ]]; then
          echo "[WARN] sharding requested but could not parse --traj-path/--repo-name; falling back to single process." >&2
          "$@"
          return $?
        fi

        # By default, we write each shard into its own file and merge at the end.
        # This keeps output ordering stable, but makes `${traj_path}` stay empty
        # until all shards finish. For faster "first results", you can opt into
        # shared append mode; the python writer uses file locks, and the shard
        # split ensures disjoint work items.
        local shard_write_mode="${PR_TRAJ_SHARD_WRITE_MODE:-merge}"
        if [[ "${shard_write_mode}" != "merge" && "${shard_write_mode}" != "shared" ]]; then
          shard_write_mode="merge"
        fi

        local traj_base="${traj_path%.jsonl}"
        local keep_shards="${PR_TRAJ_KEEP_SHARDS:-0}"

        mkdir -p "${traj_path:h}"

        local -a old_traj_shards=("${traj_base}.shard"*.jsonl(N))
        (( ${#old_traj_shards[@]} > 0 )) && rm -f "${old_traj_shards[@]}" || true

        local sft_dir="" sft_index_path="" sft_base="" sft_index_base=""
        if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
          sft_dir="${sft_path:h}"
          sft_index_path="${sft_dir}/_index/${repo_name}.jsonl"
          sft_base="${sft_path%.jsonl}"
          sft_index_base="${sft_index_path%.jsonl}"
          mkdir -p "${sft_path:h}" "${sft_index_path:h}"
          local -a old_sft_shards=("${sft_base}.shard"*.jsonl(N))
          (( ${#old_sft_shards[@]} > 0 )) && rm -f "${old_sft_shards[@]}" || true
          local -a old_idx_shards=("${sft_index_base}.shard"*.jsonl(N))
          (( ${#old_idx_shards[@]} > 0 )) && rm -f "${old_idx_shards[@]}" || true
        fi

        local -a pids=()
        local -i i=0
        for (( i=0; i<shards; i++ )); do
          local traj_write=""
          local -a shard_cmd=("${cmd[@]}")
          if [[ "${shard_write_mode}" == "shared" ]]; then
            # Shared append: each shard writes directly into the final traj path.
            traj_write="${traj_path}"
            shard_cmd+=(--traj-write-path "${traj_write}")
          else
            traj_write="${traj_base}.shard${i}.jsonl"
            shard_cmd+=(--traj-write-path "${traj_write}")
          fi
          if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
            if [[ "${shard_write_mode}" == "shared" ]]; then
              shard_cmd+=(--sft-write-path "${sft_path}" --sft-index-write-path "${sft_index_path}")
            else
              local sft_write="${sft_base}.shard${i}.jsonl"
              local sft_index_write="${sft_index_base}.shard${i}.jsonl"
              shard_cmd+=(--sft-write-path "${sft_write}" --sft-index-write-path "${sft_index_write}")
            fi
          fi
          PR_TRAJ_NUM_SHARDS="$shards" PR_TRAJ_SHARD_INDEX="$i" "${shard_cmd[@]}" &
          pids+=($!)
        done

        local ok=1 pid
        for pid in "${pids[@]}"; do
          if ! wait "$pid"; then ok=0; fi
        done
        (( ok == 1 )) || return 1

        if [[ "${shard_write_mode}" == "shared" ]]; then
          # In shared mode, each shard already appended to the final files.
          # Optionally delete any previous shard files to keep the folder tidy.
          if (( keep_shards != 1 )); then
            local -a old_traj_shards2=("${traj_base}.shard"*.jsonl(N))
            (( ${#old_traj_shards2[@]} > 0 )) && rm -f "${old_traj_shards2[@]}" || true
            if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
              local -a old_sft_shards2=("${sft_base}.shard"*.jsonl(N))
              (( ${#old_sft_shards2[@]} > 0 )) && rm -f "${old_sft_shards2[@]}" || true
              local -a old_idx_shards2=("${sft_index_base}.shard"*.jsonl(N))
              (( ${#old_idx_shards2[@]} > 0 )) && rm -f "${old_idx_shards2[@]}" || true
            fi
          fi
          return 0
        fi

        local tmp_traj="${traj_path}.tmp.$$"
        [[ -f "${traj_path}" ]] && cp -f "${traj_path}" "${tmp_traj}" || : > "${tmp_traj}"

        local tmp_sft="" tmp_idx=""
        if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
          tmp_sft="${sft_path}.tmp.$$"
          tmp_idx="${sft_index_path}.tmp.$$"
          [[ -f "${sft_path}" ]] && cp -f "${sft_path}" "${tmp_sft}" || : > "${tmp_sft}"
          [[ -f "${sft_index_path}" ]] && cp -f "${sft_index_path}" "${tmp_idx}" || : > "${tmp_idx}"
        fi

        for (( i=0; i<shards; i++ )); do
          local part="${traj_base}.shard${i}.jsonl"
          [[ -s "${part}" ]] && cat "${part}" >> "${tmp_traj}"
          if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
            local sft_part="${sft_base}.shard${i}.jsonl"
            [[ -s "${sft_part}" ]] && cat "${sft_part}" >> "${tmp_sft}"
            local idx_part="${sft_index_base}.shard${i}.jsonl"
            [[ -s "${idx_part}" ]] && cat "${idx_part}" >> "${tmp_idx}"
          fi
        done

        mv -f "${tmp_traj}" "${traj_path}"
        if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
          mv -f "${tmp_sft}" "${sft_path}"
          mv -f "${tmp_idx}" "${sft_index_path}"
        fi

        if [[ "${keep_shards}" != "1" ]]; then
          rm -f "${traj_base}.shard"*.jsonl(N) || true
          if (( write_sft == 1 )) && [[ -n "${sft_path}" ]]; then
            rm -f "${sft_base}.shard"*.jsonl(N) || true
            rm -f "${sft_index_base}.shard"*.jsonl(N) || true
          fi
        fi
        return 0
      }

      if [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "quarter_env" ]]; then
        # Prefer the recipe dataset built in Step 6.5a; rebuild only if missing/empty.
        if [[ -z "${RECIPE_DATASET:-}" ]]; then
          RECIPE_DATASET="outputs/repo_datasets/${repo}_pr_new_commit_better_recipes.jsonl"
        fi
	        if ! [[ -s "${RECIPE_DATASET}" ]]; then
	          step6_recipe_dataset_start=$(date +%s)
	          if ! python "${CODE_ROOT}/scripts/build_pr_new_commit_better_recipe_dataset.py" \
	            --repo-name "${repo}" \
	            --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl" \
	            --output-path "${RECIPE_DATASET}" \
	            "${MAX_K_ARGS[@]}"; then
	            echo "[WARN] Step 6.6 (build recipe dataset) failed for ${repo}, skipping traj." >&2
	            traj_ok=0
	          fi
	          step6_recipe_dataset_end=$(date +%s)
	          step6_recipe_dataset_secs=$(( step6_recipe_dataset_secs + step6_recipe_dataset_end - step6_recipe_dataset_start ))
	        fi
	        if (( has_new_commit_better == 1 )) && ! [[ -s "${RECIPE_DATASET}" ]]; then
	          echo "[WARN] Recipe dataset is empty for ${repo} despite NEW_COMMIT_BETTER; trajectories will be missing (likely BLANK/failed syn_issue)." >&2
	          traj_ok=0
	        fi

	        if [[ -s "${RECIPE_DATASET}" ]]; then
	          step6_traj_start=$(date +%s)
	          if ! run_pr_traj_cmd python "${CODE_ROOT}/scripts/generate_pr_new_commit_better_trajectories.py" \
	            --repo-name "${repo}" \
            --dataset-path "${RECIPE_DATASET}" \
            --traj-path "${PR_TRAJ_ROOT}/pr_new_commit_better_full_traj/${repo}.jsonl" \
            "${MAX_K_ARGS[@]}" \
            --llm-name "${PR_TRAJ_LLM_NAME_VALUE}" \
            "${SFT_ARGS[@]}"; then
            echo "[WARN] Step 6.6 (generate trajectories via quarter-env) failed for ${repo}, continuing." >&2
            traj_ok=0
          fi
          step6_traj_end=$(date +%s)
          step6_traj_secs=$(( step6_traj_secs + step6_traj_end - step6_traj_start ))
        fi
      elif [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "portable_dockerfile" ]]; then
        local REPO_DS="${PR_TRAJ_REPO_DATASET_PATH:-outputs/repo_datasets/${repo}_pr.jsonl}"
        step6_traj_start=$(date +%s)
	        if ! run_pr_traj_cmd python "${CODE_ROOT}/scripts/generate_pr_new_commit_better_trajectories.py" \
	          --repo-name "${repo}" \
	          --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl" \
	          --repo-dataset-path "${REPO_DS}" \
	          --repo-dataset-root "outputs/repo_datasets" \
	          --traj-path "${PR_TRAJ_ROOT}/pr_new_commit_better_full_traj/${repo}.jsonl" \
	          "${MAX_K_ARGS[@]}" \
	          --llm-name "${PR_TRAJ_LLM_NAME_VALUE}" \
	          "${SFT_ARGS[@]}" \
	          "${PUSH_AFTER_ARGS[@]}"; then
	          echo "[WARN] Step 6.6 (generate trajectories via portable dockerfile) failed for ${repo}, continuing." >&2
	          traj_ok=0
	        fi
        step6_traj_end=$(date +%s)
        step6_traj_secs=$(( step6_traj_secs + step6_traj_end - step6_traj_start ))
      else
        step6_traj_start=$(date +%s)
	        if ! run_pr_traj_cmd python "${CODE_ROOT}/scripts/generate_pr_new_commit_better_trajectories.py" \
	          --repo-name "${repo}" \
	          --exec-summary-path "outputs/exec_summaries/${repo}_exec_summary.jsonl" \
	          --traj-path "${PR_TRAJ_ROOT}/pr_new_commit_better_full_traj/${repo}.jsonl" \
	          "${MAX_K_ARGS[@]}" \
	          "${REBUILD_ARGS[@]}" \
	          --llm-name "${PR_TRAJ_LLM_NAME_VALUE}" \
	          "${SFT_ARGS[@]}" \
	          "${PUSH_AFTER_ARGS[@]}"; then
	          echo "[WARN] Step 6.6 (generate trajectories) failed for ${repo}, continuing." >&2
	          traj_ok=0
	        fi
        step6_traj_end=$(date +%s)
        step6_traj_secs=$(( step6_traj_secs + step6_traj_end - step6_traj_start ))
      fi
	    else
	      echo "[info] PR_GEN_TRAJ=0, skipping trajectory generation for ${repo}"
	    fi

	    # Final sanity: if the repo has NEW_COMMIT_BETTER commits and we intended
	    # to generate trajectories, require non-empty traj outputs. Otherwise
	    # treat traj as failed so we don't destructively clean repos needed for
	    # a resume/retry.
	    if (( has_new_commit_better == 1 )) && [[ "${PR_GEN_TRAJ_VALUE}" == "1" ]]; then
	      local traj_full_path="${PR_TRAJ_ROOT}/pr_new_commit_better_full_traj/${repo}.jsonl"
	      if ! [[ -s "${traj_full_path}" ]]; then
	        traj_ok=0
	      fi
	      if [[ "${PR_GEN_SFT_TRAJ_VALUE}" == "1" ]]; then
	        local traj_sft_path="${PR_TRAJ_ROOT}/pr_new_commit_better_only_context/${repo}.jsonl"
	        if ! [[ -s "${traj_sft_path}" ]]; then
	          traj_ok=0
	        fi
	      fi
	    fi

	    # Cleanup local images after push (unchanged)
	    local PR_CLEAN_LOCAL_IMAGES_AFTER_PUSH_VALUE="${PR_CLEAN_LOCAL_IMAGES_AFTER_PUSH:-1}"
	    if [[ "${PR_TRAJ_ENV_MODE_VALUE}" == "final_image" ]] && [[ "${PR_PUSH_IMAGES_VALUE}" == "1" ]] && [[ "${PR_CLEAN_LOCAL_IMAGES_AFTER_PUSH_VALUE}" == "1" ]]; then
	      step6_cleanup_start=$(date +%s)
	      if command -v flock >/dev/null 2>&1; then
	        flock /tmp/swe_next2_pr_image_cleanup.lock python - "${repo}" "${DOCKERHUB_REPO}" <<'PY'
	import json, subprocess
	import sys
	from pathlib import Path
	
	repo = sys.argv[1] if len(sys.argv) > 1 else ""
	dockerhub_repo = sys.argv[2] if len(sys.argv) > 2 else ""
	exec_summary = Path('outputs/exec_summaries') / f'{repo}_exec_summary.jsonl'
	push_log = Path('outputs/logs/pr_new_commit_better_push_images.log')

commits=[]
if exec_summary.is_file():
    for line in exec_summary.read_text(encoding='utf-8', errors='ignore').splitlines():
        if not line.strip():
            continue
        try:
            o=json.loads(line)
        except Exception:
            continue
        if o.get('exec_type') == 'NEW_COMMIT_BETTER':
            c=o.get('new_commit_hash')
            if isinstance(c,str) and c:
                commits.append(c)
commits=list(dict.fromkeys(commits))

pushed=set()
if push_log.is_file():
    for line in push_log.read_text(encoding='utf-8', errors='ignore').splitlines():
        if not line.strip():
            continue
        try:
            o=json.loads(line)
        except Exception:
            continue
        if o.get('repo_name') != repo:
            continue
        if o.get('status') != 'success':
            continue
        if not o.get('pushed'):
            continue
        ch=o.get('commit_hash')
        if isinstance(ch,str) and ch:
            pushed.add(ch)

to_clean=[c for c in commits if c in pushed]
if not to_clean:
    print(f'[cleanup] repo={repo}: no confirmed-pushed commits to clean (exec_commits={len(commits)} pushed_log={len(pushed)})')
    raise SystemExit(0)

print(f'[cleanup] repo={repo}: removing local final image tags for {len(to_clean)} pushed commits')
	for c in to_clean:
	    local_tag=f'local/{repo}_final:{c}'
	    remote_tag=f'{dockerhub_repo}:{c}' if dockerhub_repo else ''
	    for tag in (local_tag, remote_tag):
	        if not tag:
	            continue
	        subprocess.run(['docker','rmi','-f',tag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
PY
	      else
	        echo "[WARN] flock not found; skipping PR local image cleanup lock" >&2
	      fi
	      step6_cleanup_end=$(date +%s)
	      step6_cleanup_secs=$(( step6_cleanup_secs + step6_cleanup_end - step6_cleanup_start ))
	    fi

    step6_end=$(date +%s)
    step6_secs=$(( step6_end - step6_start ))

    repo_end=$(date +%s)
    total_secs=$(( repo_end - repo_start ))

    # 6.7 write per-repo stats -- FIX: python3.8 compatible typing
    REPO_KEY="${repo}" \
      REPO_SLUG="${repo_slug}" \
      STEP1_SECS="${step1_secs}" \
      STEP2_SECS="${step2_secs}" \
      STEP2A_SECS="${step2a_secs}" \
      STEP2B_SECS="${step2b_secs}" \
      STEP3_SECS="${step3_secs}" \
      STEP5_SECS="${step5_secs}" \
      STEP6_SECS="${step6_secs}" \
      STEP6_BUILD_IMAGES_SECS="${step6_build_images_secs}" \
      STEP6_RECIPE_DATASET_SECS="${step6_recipe_dataset_secs}" \
      STEP6_TRAJ_SECS="${step6_traj_secs}" \
      STEP6_CLEANUP_SECS="${step6_cleanup_secs}" \
      CLEAN_CACHE_SECS="${clean_cache_secs}" \
      TOTAL_SECS="${total_secs}" \
      PR_MAX_PRS_PER_REPO="${PR_MAX_PRS_PER_REPO_VALUE}" \
      PR_MAX_COMMITS_PER_REPO="${PR_MAX_COMMITS_PER_REPO_VALUE}" \
      PR_N_CPUS="${PR_N_CPUS_VALUE}" \
      PR_N_CPUS_DOCKER="${PR_N_CPUS_DOCKER_VALUE}" \
      PR_SHRINK_REPOS="${PR_SHRINK_REPOS_VALUE}" \
      PR_BUILD_DOCKERS_IN_EXTRACT="${PR_BUILD_DOCKERS_IN_EXTRACT_VALUE}" \
      PR_GEN_TRAJ="${PR_GEN_TRAJ_VALUE}" \
      PR_GEN_SFT_TRAJ="${PR_GEN_SFT_TRAJ_VALUE}" \
      PR_TRAJ_ENV_MODE="${PR_TRAJ_ENV_MODE_VALUE}" \
      PR_TRAJ_NUM_SHARDS="${PR_TRAJ_NUM_SHARDS:-1}" \
      PR_TRAJ_LLM_NAME="${PR_TRAJ_LLM_NAME_VALUE}" \
      PR_TRAJ_MAX_PER_REPO="${PR_TRAJ_MAX_PER_REPO_VALUE}" \
      PR_TRAJ_PUSH_AFTER_EACH="${PR_TRAJ_PUSH_AFTER_EACH_VALUE}" \
      PR_BUILD_IMAGES="${PR_BUILD_IMAGES_VALUE}" \
      PR_PUSH_IMAGES="${PR_PUSH_IMAGES_VALUE}" \
      PR_DOCKERHUB_NAMESPACE="${PR_DOCKERHUB_NAMESPACE_VALUE}" \
      PR_DOCKERHUB_SUFFIX="${PR_DOCKERHUB_SUFFIX_VALUE}" \
      python - <<'PY' || { echo "[WARN] stats writer failed for repo, continuing." >&2; true; }
import json, os, time
from collections import Counter
from pathlib import Path

repo_key = os.environ["REPO_KEY"]
repo_slug = os.environ.get("REPO_SLUG") or repo_key
root = Path("outputs")

def env_int(name, default=0):
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return default

timings = {
    "clean_cache_seconds": env_int("CLEAN_CACHE_SECS"),
    "step1_seconds": env_int("STEP1_SECS"),
    "step2_seconds": env_int("STEP2_SECS"),
    "step2a_env_profiles_seconds": env_int("STEP2A_SECS"),
    "step2b_testextract_seconds": env_int("STEP2B_SECS"),
    "step3_dataset_seconds": env_int("STEP3_SECS"),
    "step5_exec_summary_seconds": env_int("STEP5_SECS"),
    "step6_total_seconds": env_int("STEP6_SECS"),
    "step6_build_images_seconds": env_int("STEP6_BUILD_IMAGES_SECS"),
    "step6_recipe_dataset_seconds": env_int("STEP6_RECIPE_DATASET_SECS"),
    "step6_traj_seconds": env_int("STEP6_TRAJ_SECS"),
    "step6_cleanup_seconds": env_int("STEP6_CLEANUP_SECS"),
    "total_seconds": env_int("TOTAL_SECS"),
}

commit_dir = root / "commit_data_pr" / repo_key
n_commits = len(list(commit_dir.glob("*.json"))) if commit_dir.exists() else 0

repos_root = root / "repos"
n_exec = 0
if repos_root.exists():
    repo_root = repos_root / repo_key
    if repo_root.exists():
        for d in repo_root.iterdir():
            if (d / "execution_result.json").exists():
                n_exec += 1
    for d in repos_root.glob(f"{repo_key}_*"):
        if (d / "execution_result.json").exists():
            n_exec += 1

ds_path = root / "repo_datasets" / f"{repo_key}_pr.jsonl"
n_rows = 0
if ds_path.exists() and ds_path.stat().st_size > 0:
    with ds_path.open("r", encoding="utf-8", errors="ignore") as f:
        for _ in f:
            n_rows += 1

summary_path = root / "exec_summaries" / f"{repo_key}_exec_summary.jsonl"
exec_counts = Counter()
if summary_path.is_file() and summary_path.stat().st_size > 0:
    for line in summary_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        et = o.get("exec_type")
        if isinstance(et, str) and et:
            exec_counts[et] += 1

traj_root = Path(os.environ.get("PR_TRAJ_ROOT", "outputs/traj"))
traj_full = traj_root / "pr_new_commit_better_full_traj" / f"{repo_key}.jsonl"
traj_sft = traj_root / "pr_new_commit_better_only_context" / f"{repo_key}.jsonl"
traj_idx = traj_root / "pr_new_commit_better_only_context" / "_index" / f"{repo_key}.jsonl"

def count_lines(p):
    if not p.is_file() or p.stat().st_size == 0:
        return 0
    with p.open("r", encoding="utf-8", errors="ignore") as f:
        return sum(1 for _ in f if _.strip())

payload = {
    "repo_name": repo_slug,
    "repo_key": repo_key,
    "repo_slug": repo_slug,
    "timestamp": int(time.time()),
    "step1_seconds": timings["step1_seconds"],
    "step2_seconds": timings["step2_seconds"],
    "step3_seconds": timings["step3_dataset_seconds"],
    "timings": timings,
    "n_pr_commits": int(n_commits),
    "n_exec_results": int(n_exec),
    "n_dataset_rows": int(n_rows),
    "exec_summary_total": int(sum(exec_counts.values())),
    "exec_summary_counts": dict(exec_counts),
    "n_traj_full_rows": count_lines(traj_full),
    "n_traj_sft_rows": count_lines(traj_sft),
    "n_traj_index_rows": count_lines(traj_idx),
    "config": {
        "PR_MAX_PRS_PER_REPO": os.environ.get("PR_MAX_PRS_PER_REPO", ""),
        "PR_MAX_COMMITS_PER_REPO": os.environ.get("PR_MAX_COMMITS_PER_REPO", ""),
        "PR_N_CPUS": os.environ.get("PR_N_CPUS", ""),
        "PR_N_CPUS_DOCKER": os.environ.get("PR_N_CPUS_DOCKER", ""),
        "PR_SHRINK_REPOS": os.environ.get("PR_SHRINK_REPOS", ""),
        "PR_BUILD_DOCKERS_IN_EXTRACT": os.environ.get("PR_BUILD_DOCKERS_IN_EXTRACT", ""),
        "PR_CLEANUP_AFTER_REPO": os.environ.get("PR_CLEANUP_AFTER_REPO", ""),
        "PR_GEN_TRAJ": os.environ.get("PR_GEN_TRAJ", ""),
        "PR_GEN_SFT_TRAJ": os.environ.get("PR_GEN_SFT_TRAJ", ""),
        "PR_TRAJ_ENV_MODE": os.environ.get("PR_TRAJ_ENV_MODE", ""),
        "PR_TRAJ_NUM_SHARDS": os.environ.get("PR_TRAJ_NUM_SHARDS", ""),
        "PR_TRAJ_MAX_PER_REPO": os.environ.get("PR_TRAJ_MAX_PER_REPO", ""),
        "PR_TRAJ_LLM_NAME": os.environ.get("PR_TRAJ_LLM_NAME", ""),
        "PR_TRAJ_PUSH_AFTER_EACH": os.environ.get("PR_TRAJ_PUSH_AFTER_EACH", ""),
        "PR_BUILD_IMAGES": os.environ.get("PR_BUILD_IMAGES", ""),
        "PR_PUSH_IMAGES": os.environ.get("PR_PUSH_IMAGES", ""),
        "PR_DOCKERHUB_NAMESPACE": os.environ.get("PR_DOCKERHUB_NAMESPACE", ""),
        "PR_DOCKERHUB_SUFFIX": os.environ.get("PR_DOCKERHUB_SUFFIX", ""),
    },
}

stats_dir = root / "pr_stats"
stats_dir.mkdir(parents=True, exist_ok=True)
out_path = stats_dir / f"{repo_key}.json"
out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"Wrote stats to {out_path}")
PY

    # shrink intermediates (best-effort)  -- FIX: python3.8 compatible + guarded
	    local PR_CLEANUP_AFTER_REPO_VALUE="${PR_CLEANUP_AFTER_REPO:-1}"
	    if [[ "${PR_CLEANUP_AFTER_REPO_VALUE}" == "1" ]]; then
	      local PR_CLEANUP_REQUIRE_TRAJ_SUCCESS_VALUE="${PR_CLEANUP_REQUIRE_TRAJ_SUCCESS:-1}"
	      local PR_CLEANUP_REQUIRE_TESTEXTRACT_SUCCESS_VALUE="${PR_CLEANUP_REQUIRE_TESTEXTRACT_SUCCESS:-1}"

	      # Only run destructive cleanup AFTER we have successfully generated trajectories.
	      # This avoids destroying repo snapshots that may be needed for later traj runs
	      # (e.g., if a prior run generated exec summaries but not trajectories).
	      if [[ "${PR_GEN_TRAJ_VALUE}" != "1" ]]; then
	        echo "[cleanup] PR_CLEANUP_AFTER_REPO=1 but PR_GEN_TRAJ!=1; skipping destructive cleanup (set PR_GEN_TRAJ=1 to enable)."
	      elif [[ "${PR_CLEANUP_REQUIRE_TESTEXTRACT_SUCCESS_VALUE}" == "1" ]] && (( step2b_ok != 1 )); then
	        echo "[cleanup] PR_CLEANUP_AFTER_REPO=1 but testextract failed for ${repo}; skipping destructive cleanup (set PR_CLEANUP_REQUIRE_TESTEXTRACT_SUCCESS=0 to force)."
	      elif [[ "${PR_CLEANUP_REQUIRE_TRAJ_SUCCESS_VALUE}" == "1" ]] && (( traj_attempted != 1 || traj_ok != 1 )); then
	        echo "[cleanup] PR_CLEANUP_AFTER_REPO=1 but trajectories were not successfully generated for ${repo}; skipping destructive cleanup (set PR_CLEANUP_REQUIRE_TRAJ_SUCCESS=0 to force)."
	      else
	        echo "[cleanup] PR_CLEANUP_AFTER_REPO=1: shrinking large intermediates for ${repo} (keeping repo sources + metadata)"
	      if ! REPO_KEY="${repo}" python - <<'PY'
import os, shutil
from pathlib import Path

repo = (os.environ.get("REPO_KEY") or "").strip()
if not repo:
    raise SystemExit(0)

repos_root = Path("outputs") / "repos"
roots = []

new_root = repos_root / repo
if new_root.is_dir():
    roots.append(new_root)

hexdigits = set("0123456789abcdef")
for legacy in repos_root.iterdir():
    if not legacy.is_dir():
        continue
    name = legacy.name
    prefix = f"{repo}_"
    if not name.startswith(prefix):
        continue
    suffix = name[len(prefix):]
    if len(suffix) < 7:
        continue
    if not all(c in hexdigits for c in suffix.lower()):
        continue
    roots.append(legacy)

def shrink_commit_dir(commit_dir):
    keep = commit_dir / "execution_result.json"
    if not keep.is_file():
        shutil.rmtree(commit_dir, ignore_errors=True)
        return
    # Preserve source tree and JSON metadata; remove only heavy / regeneratable dirs.
    heavy_dir_names = {
        ".git",
        ".venv",
        "venv",
        "r2e_tests",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
        ".eggs",
        "build",
        "dist",
        "node_modules",
        ".ipynb_checkpoints",
    }
    for name in heavy_dir_names:
        target = commit_dir / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)

    # Also drop common cache dirs anywhere under the repo.
    for pat in ["__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".ipynb_checkpoints"]:
        for p in commit_dir.rglob(pat):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)

    # Remove pyc and other tiny caches.
    for p in commit_dir.rglob("*.pyc"):
        try:
            p.unlink()
        except Exception:
            pass

for root in roots:
    if root == new_root:
        for commit_dir in list(root.iterdir()):
            if commit_dir.is_dir():
                shrink_commit_dir(commit_dir)
        for commit_dir in list(root.iterdir()):
            if commit_dir.is_dir():
                try:
                    next(commit_dir.iterdir())
                except StopIteration:
                    shutil.rmtree(commit_dir, ignore_errors=True)
    else:
        shrink_commit_dir(root)
PY
	      then
	        echo "[WARN] cleanup shrink failed for ${repo}, continuing." >&2
	      fi
	      rm -rf "outputs/commit_data_pr/${repo}" || true
	      rm -rf "outputs/test_data_pr/${repo}" || true
	      fi
	    fi

    echo "[info] Updating aggregated commit exec stats after ${repo}: outputs/commit_exec_stats.json"
    update_aggregated_commit_exec_stats

    # Build cache cleanup: only prune after we have successfully generated
    # trajectories (when requested) and updated aggregated stats.
    if [[ "${PR_PRUNE_BUILD_CACHE_AFTER_REPO:-1}" == "1" ]]; then
      if [[ "${PR_GEN_TRAJ_VALUE}" == "1" ]] && (( traj_attempted == 1 )) && (( traj_ok == 1 )) && [[ -s "outputs/commit_exec_stats.json" ]]; then
        local traj_root="${PR_TRAJ_ROOT:-outputs/traj}"
        local traj_full_path="${traj_root}/pr_new_commit_better_full_traj/${repo}.jsonl"
        if [[ -s "${traj_full_path}" ]]; then
          _prune_build_cache_after_repo_locked "${repo}" || true
        else
          echo "[cache] repo=${repo}: skip prune (missing traj: ${traj_full_path})"
        fi
      else
        echo "[cache] repo=${repo}: skip prune (traj not complete or stats missing)"
      fi
    fi

    echo "Finished repo: ${repo}"
  } 2>&1 | tee "${LOG_FILE}"

  return ${pipestatus[1]}
}

# ---- Run repos (parallel pool) ----
PR_PIPELINE_MAX_PARALLEL_VALUE="${PR_PIPELINE_MAX_PARALLEL:-4}"

# EXTRA FIX (from your tqdm “jumping” symptom): if only 1 repo, force serial.
if (( ${#REPOS_TO_RUN[@]} <= 1 )); then
  PR_PIPELINE_MAX_PARALLEL_VALUE=1
fi

typeset -i failures=0
if (( PR_PIPELINE_MAX_PARALLEL_VALUE <= 1 )); then
  for repo in "${REPOS_TO_RUN[@]}"; do
    set +e
    process_repo "${repo}"
    rc=$?
    set -e
    (( rc != 0 )) && failures=$(( failures + 1 ))
  done
else
  echo "[info] PR_PIPELINE_MAX_PARALLEL=${PR_PIPELINE_MAX_PARALLEL_VALUE} (repos will run concurrently; may stress Docker/disk/CPU)"
  typeset -a pids=()
  PR_PIPELINE_POLL_SECS_VALUE="${PR_PIPELINE_POLL_SECS:-0.5}"

  for repo in "${REPOS_TO_RUN[@]}"; do
    process_repo "${repo}" &
    pids+=($!)

    while (( ${#pids[@]} >= PR_PIPELINE_MAX_PARALLEL_VALUE )); do
      finished_pid=""
      while [[ -z "${finished_pid}" ]]; do
        for (( i=1; i<=${#pids[@]}; i++ )); do
          pid="${pids[i]}"
          if ! kill -0 "${pid}" 2>/dev/null; then
            finished_pid="${pid}"
            pids[i]=()
            pids=("${pids[@]}")
            break
          fi
        done
        [[ -z "${finished_pid}" ]] && sleep "${PR_PIPELINE_POLL_SECS_VALUE}"
      done
      set +e
      wait "${finished_pid}"
      rc=$?
      set -e
      (( rc != 0 )) && failures=$(( failures + 1 ))
    done
  done

  for pid in "${pids[@]}"; do
    set +e
    wait "${pid}"
    rc=$?
    set -e
    (( rc != 0 )) && failures=$(( failures + 1 ))
  done
fi

echo "[info] Updating aggregated commit exec stats: outputs/commit_exec_stats.json (keyed by GitHub slug)"
update_aggregated_commit_exec_stats

if (( failures > 0 )); then
  echo "[error] ${failures} repo job(s) failed." >&2
  exit 1
fi

echo "All done."
