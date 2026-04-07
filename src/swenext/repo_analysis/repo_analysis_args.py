from enum import Enum
from pydantic import BaseModel, Field

from swenext.repo_analysis.constants import *

try:
    from r2e.llms import LLMArgs
except ImportError:
    class LLMArgs(BaseModel):
        """Minimal fallback when the upstream r2e package is unavailable."""

        # Default to a reasonably capable, cost-effective model so that
        # callers do not need to pass --model_name explicitly.
        model_name: str = Field("gpt-4.1-mini")
        max_tokens: int = Field(4096, ge=1)
        temperature: float = Field(0.0, ge=0.0)


class RepoName(str, Enum):
    sympy = "sympy"
    pandas = "pandas"
    numpy = "numpy"
    scrapy = "scrapy"
    tornado = "tornado"
    statsmodels = "statsmodels"
    pillow = "pillow"
    pyramid = "pyramid"
    datalad = "datalad"
    aiohttp = "aiohttp"
    mypy = "mypy"
    coveragepy = "coveragepy"
    orange3 = "orange3"
    bokeh = "bokeh"
    black = "black"
    awesomepython = "awesomepython"
    ytdlp = "ytdlp"
    fastapi = "fastapi"
    whisper = "whisper"
    manim = "manim"
    tfmodels = "tfmodels"
    flask = "flask"
    localstack = "localstack"
    youget = "youget"
    nltk = "nltk"
    apprise = "apprise"
    precommit = "precommit"
    moviepy = "moviepy"
    beets = "beets"
    seaborn = "seaborn"
    pelican = "pelican"
    pytest = "pytest"
    pytube = "pytube"
    werkzeug = "werkzeug"
    # third wave from packages_python_over200_filtered.csv
    x_anylabeling = "x_anylabeling"
    scrapling = "scrapling"
    chinese_province_city_area_mapper = "chinese_province_city_area_mapper"
    codechecker = "codechecker"
    gns3_gui = "gns3_gui"
    libcst = "libcst"
    psdash = "psdash"
    pylatex = "pylatex"
    financetoolkit = "financetoolkit"
    kaggle_api = "kaggle_api"
    dominate = "dominate"
    claude_code_usage_monitor = "claude_code_usage_monitor"
    playwright_python = "playwright_python"
    omnizart = "omnizart"
    megatron_lm = "megatron_lm"
    nuitka = "nuitka"
    flake8 = "flake8"
    agency_swarm = "agency_swarm"
    flower = "flower"
    investpy = "investpy"
    ansible_lint = "ansible_lint"
    django_anymail = "django_anymail"
    python_client = "python_client"
    auto_pytorch = "auto_pytorch"
    tartube = "tartube"
    bytewax = "bytewax"
    ipython_sql = "ipython_sql"
    gmail = "gmail"
    clearml = "clearml"
    cloudpickle = "cloudpickle"
    sqlite_web = "sqlite_web"
    python_phonenumbers = "python_phonenumbers"
    droidrun = "droidrun"
    esptool = "esptool"
    encodec = "encodec"
    fastapi_2 = "fastapi_2"
    ansible_cmdb = "ansible_cmdb"
    feeluown = "feeluown"
    flasgger = "flasgger"
    freemocap = "freemocap"
    django_jet = "django_jet"
    pyftpdlib = "pyftpdlib"
    git_cola = "git_cola"
    free_python_games = "free_python_games"
    ttkbootstrap = "ttkbootstrap"
    ivre = "ivre"
    buku = "buku"
    django_constance = "django_constance"
    sorl_thumbnail = "sorl_thumbnail"
    jrnl = "jrnl"
    ssh_audit = "ssh_audit"
    kalliope = "kalliope"
    kivymd = "kivymd"
    liquidctl = "liquidctl"
    grab = "grab"
    boltons = "boltons"
    sumy = "sumy"
    sslyze = "sslyze"
    napari = "napari"
    beeswithmachineguns = "beeswithmachineguns"
    gita = "gita"
    plover = "plover"
    equinox = "equinox"
    scalene = "scalene"
    great_tables = "great_tables"
    flake8_2 = "flake8_2"
    eve = "eve"
    hatch = "hatch"
    pyparsing = "pyparsing"
    mutagen = "mutagen"
    parse = "parse"
    quantstats = "quantstats"
    rasterio = "rasterio"
    jetson_stats = "jetson_stats"
    scikit_plot = "scikit_plot"
    filterpy = "filterpy"
    faust = "faust"
    spiffworkflow = "spiffworkflow"
    sickchill = "sickchill"
    colorama = "colorama"
    hangups = "hangups"
    macast = "macast"
    graphviz = "graphviz"

    @classmethod
    def _missing_(cls, value):
        """
        Allow dynamic repositories to be represented as RepoName instances
        at runtime. When a value is not one of the statically-declared
        enum members we create a synthetic member whose value is the
        original string and whose name is a sanitized identifier.

        This keeps the existing RepoName API working for known repos
        while letting the wider pipeline accept arbitrary repo_name
        strings (e.g., owner_repo for newly added upstream clones).
        """
        if not isinstance(value, str):
            return None

        import re as _re

        base = value
        sanitized = _re.sub(r"[^0-9A-Za-z_]", "_", base)
        if not sanitized:
            sanitized = "repo"
        if sanitized[0].isdigit():
            sanitized = "_" + sanitized

        candidate = sanitized
        suffix = 2
        # Ensure we don't collide with an existing member name.
        while candidate in cls.__members__:
            candidate = f"{sanitized}_{suffix}"
            suffix += 1

        obj = str.__new__(cls, value)
        obj._name_ = candidate
        obj._value_ = value
        cls._member_map_[candidate] = obj
        cls._value2member_map_[value] = obj
        cls._member_names_.append(candidate)
        return obj


class RepoAnalysisArgs(BaseModel):
    # Support both the legacy RepoName enum and plain string identifiers
    # (for dynamically-added repositories).
    repo_name: RepoName | str
    n_cpus: int = Field(32, ge=1)
    use_local_commit_data: bool = Field(True)
    max_commits: int | None = Field(None, ge=1)

    @property
    def repo_id(self) -> str:
        """
        Canonical string identifier for this repository, regardless of
        whether repo_name is a RepoName enum member or a plain string.
        """
        value = self.repo_name
        if isinstance(value, RepoName):
            return value.value
        return str(value)

    @property
    def repo_dir(self):
        key = self.repo_id.upper() + "_DIR"
        if key in globals():
            return globals()[key]
        # Fallback for dynamically-added repos: treat repo_id as the
        # directory name under UPSTREAM_REPOS_ROOT.
        return UPSTREAM_REPOS_ROOT / self.repo_id

    @property
    def gcp_commit_data_dir(self):
        key = self.repo_id.upper() + "_COMMIT_DATA_DIR"
        path = globals()[key] if key in globals() else (EDITS_DIR / "commit_data" / self.repo_id)
        path.mkdir(parents=True, exist_ok=True)
        globals()[key] = path
        return path

    @property
    def local_commit_data_dir(self):
        key = "LOCAL_" + self.repo_id.upper() + "_COMMIT_DATA_DIR"
        path = globals()[key] if key in globals() else (LOCAL_COMMIT_DATA_ROOT / self.repo_id)
        path.mkdir(parents=True, exist_ok=True)
        globals()[key] = path
        return path

    @property
    def commit_data_dir(self):
        return (
            self.local_commit_data_dir
            if self.use_local_commit_data
            else self.gcp_commit_data_dir
        )

    @property
    def test_data_dir(self):
        key = self.repo_id.upper() + "_TEST_DATA_DIR"
        path = globals()[key] if key in globals() else (LOCAL_TEST_DATA_ROOT / self.repo_id)
        path.mkdir(parents=True, exist_ok=True)
        globals()[key] = path
        return path

    @property
    def pr_commit_data_dir(self):
        key = "LOCAL_" + self.repo_id.upper() + "_PR_COMMIT_DATA_DIR"
        path = globals()[key] if key in globals() else (LOCAL_PR_COMMIT_DATA_ROOT / self.repo_id)
        path.mkdir(parents=True, exist_ok=True)
        globals()[key] = path
        return path

    @property
    def pr_test_data_dir(self):
        key = self.repo_id.upper() + "_PR_TEST_DATA_DIR"
        path = globals()[key] if key in globals() else (LOCAL_PR_TEST_DATA_ROOT / self.repo_id)
        path.mkdir(parents=True, exist_ok=True)
        globals()[key] = path
        return path

    @property
    def parameterized_dockerfile(self):
        return (
            "src/swenext/repo_analysis/base_dockerfiles/"
            f"Dockerfile.{self.repo_id}"
        )

    ## TODO: remove these old install configurations, now we use `install_utils/{repo_name}_install.sh`
    # @property
    # def envsetup_cmd(self):
    #     if self.repo_name == RepoName.sympy:
    #         return "uv venv --python=python3.8"
    #     if self.repo_name == RepoName.pandas:
    #         return "uv venv --python=python3.10"
    #     if self.repo_name == RepoName.statsmodels:
    #         return "source .venv/bin/activate"
    #     raise NotImplementedError("only sympy is supported for now")

    # @property
    # def preinstall_cmd(self):
    #     if self.repo_name == RepoName.sympy:
    #         return "source .venv/bin/activate && uv pip install numpy mpmath pytest ipython numexpr"
    #     if self.repo_name == RepoName.pandas:
    #         VERSIONEER_COMMAND = 'echo -e "[versioneer]\nVCS = git\nstyle = pep440\nversionfile_source = pandas/_version.py\nversionfile_build = pandas/_version.py\ntag_prefix =\nparentdir_prefix = pandas-" > setup.cfg && versioneer install'
    #         return f'source .venv/bin/activate && uv pip install --upgrade setuptools "numpy==0.17.*" "cython<=0.30" python-dateutil pytz pytest hypothesis versioneer && {VERSIONEER_COMMAND}'
    #     if self.repo_name == RepoName.statsmodels:
    #         return "uv pip install -r numpy scipy pandas patsy"
    #     raise NotImplementedError("only sympy is supported for now")

    # @property
    # def install_cmd(self):
    #     if self.repo_name == RepoName.sympy:
    #         return "source .venv/bin/activate && uv pip install -e ."
    #     if self.repo_name == RepoName.pandas:
    #         return "source .venv/bin/activate && rm -f pyproject.toml && CFLAGS='-O0 -Wno-error=array-bounds' uv run python setup.py build_ext --inplace -j 4"
    #     if self.repo_name == RepoName.statsmodels:
    #         return "source .venv/bin/activate && uv pip install -e ."
    #     raise NotImplementedError("only sympy is supported for now")

    @property
    def tests_cmd(self):
        """
        Unified test command for all repositories.

        We always run only the PR-generated tests under r2e_tests to
        keep behaviour consistent across repos and avoid repo-specific
        differences in which tests are executed.
        """
        base_cmd = (
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 "
            "PYTHONWARNINGS='ignore::UserWarning,ignore::SyntaxWarning' "
            ".venv/bin/python -W ignore -m pytest -rA"
        )
        return f"{base_cmd} r2e_tests"


class RepoAnalysisLoadArgs(RepoAnalysisArgs):
    N: int | None = Field(None)
    load_verbose: bool = Field(True)
    load_run_parallel: bool = Field(True)

    # filters
    keep_only_small_commits: bool = Field(True)
    keep_only_python_commits: bool = Field(True)
    keep_only_non_docstring_commits: bool = Field(True)
    keep_only_bug_edit_commits: bool = Field(False)
    keep_only_testmatch_commits: bool = Field(False)
    keep_only_test_entity_edit_commits: bool = Field(False)

    ## repo specific
    ### pandas date
    keep_pandas_year_cutoff: bool = Field(False)
    ### mypy test file edit
    keep_only_mypy_test_edit: bool = Field(False)

    # heuristics

    ## long
    max_num_non_test_files: int = Field(5, ge=0)
    max_num_non_test_edited_lines: int = Field(200, ge=0)
    max_patch_length: int = Field(10000, ge=0)

    ## bugedit
    max_num_nontest_deleted_entities: int = Field(0, ge=0)
    max_num_nontest_added_entities: int = Field(1, ge=0)
    max_num_nontest_edited_entities: int = Field(4, ge=0)
    max_num_statement_entities: int = Field(6, ge=0)


class RepoAnalysisTestExtractArgs(RepoAnalysisLoadArgs, LLMArgs):
    clean_old_runs: bool = Field(False)

    # LLM+Docker environment configuration
    use_llm_docker_env: bool = Field(False)
    llm_docker_max_iterations: int = Field(1, ge=1)

    chunk_size: int = Field(50, ge=1)
    start_chunk: int = Field(0, ge=0)

    rebuild_dockers: bool = Field(True)
    build_dockers: bool = Field(False)
    push_dockers: bool = Field(False)
    cleanup_dockers: bool = Field(False)

    # Remote registry/repo prefix for pushing/pulling per-commit images.
    # Examples:
    #   - DockerHub user/org: "namanjain12"
    #   - Private registry namespace: "registry.example.com/r2egym"
    docker_remote_prefix: str = Field("namanjain12")

    n_cpus_docker: int = Field(10, ge=1)

    # Optional: shrink per-commit repo directories under outputs/repos
    # after writing execution artifacts, to save disk space. When enabled,
    # we keep only the JSON metadata files and remove heavy directories
    # like .git, .venv, __pycache__, and r2e_tests.
    shrink_repo_dirs: bool = Field(True)

    # Prefer using a shared, per-quarter Docker environment (derived
    # from env profiles) for running tests, reusing the same container
    # image across many PR commits. When disabled, falls back to the
    # older per-commit venv + optional LLM Docker flow.
    use_quarter_docker_env: bool = Field(True)


class PRRepoAnalysisTestExtractArgs(RepoAnalysisTestExtractArgs):
    # PR pipeline defaults: prefer *not* building per-commit final images during
    # the PR extraction stage (it can create massive BuildKit cache and quickly
    # exhaust disk). Final images for NEW_COMMIT_BETTER commits are built/pushed
    # later by the dedicated build-and-traj stage in run_pr_pipeline.zsh.
    rebuild_dockers: bool = Field(False)
    build_dockers: bool = Field(False)
    push_dockers: bool = Field(False)
    cleanup_dockers: bool = Field(False)

    @property
    def commit_data_dir(self):
        return self.pr_commit_data_dir

    @property
    def test_data_dir(self):
        return self.pr_test_data_dir
