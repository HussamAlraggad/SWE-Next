import os
from pathlib import Path

HOME_DIR = Path(os.path.expanduser("~"))
EDITS_DIR = HOME_DIR / "buckets" / "edits_data"

# All local outputs (data, per-commit repos, etc.) live under a single
# top-level directory to keep the project root uncluttered.
OUTPUT_ROOT = Path("outputs")
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

# Base clones of upstream repositories (e.g., black, sympy, fastapi).
UPSTREAM_REPOS_ROOT = OUTPUT_ROOT / "upstream_repos"
UPSTREAM_REPOS_ROOT.mkdir(parents=True, exist_ok=True)


repo_str_names = [
    "sympy",
    "pandas",
    "numpy",
    "scrapy",
    "tornado",
    "statsmodels",
    "pillow",
    "pyramid",
    "datalad",
    "aiohttp",
    "mypy",
    "coveragepy",
    "orange3",
    "bokeh",
    "black",
    # additional repos integrated from packages_python_over200_filtered.csv
    "awesomepython",
    "ytdlp",
    "fastapi",
    "whisper",
    "manim",
    "tfmodels",
    "flask",
    "localstack",
    "youget",
    # second wave from packages_python_over200_filtered.csv
    "nltk",
    "apprise",
    "precommit",
    "moviepy",
    "beets",
    "seaborn",
    "pelican",
    "pytest",
    "pytube",
    "werkzeug",
    # third wave from packages_python_over200_filtered.csv
    "x_anylabeling",
    "scrapling",
    "chinese_province_city_area_mapper",
    "codechecker",
    "gns3_gui",
    "libcst",
    "psdash",
    "pylatex",
    "financetoolkit",
    "kaggle_api",
    "dominate",
    "claude_code_usage_monitor",
    "playwright_python",
    "omnizart",
    "megatron_lm",
    "nuitka",
    "flake8",
    "agency_swarm",
    "flower",
    "investpy",
    "ansible_lint",
    "django_anymail",
    "python_client",
    "auto_pytorch",
    "tartube",
    "bytewax",
    "ipython_sql",
    "gmail",
    "clearml",
    "cloudpickle",
    "sqlite_web",
    "python_phonenumbers",
    "droidrun",
    "esptool",
    "encodec",
    "fastapi_2",
    "ansible_cmdb",
    "feeluown",
    "flasgger",
    "freemocap",
    "django_jet",
    "pyftpdlib",
    "git_cola",
    "free_python_games",
    "ttkbootstrap",
    "ivre",
    "buku",
    "django_constance",
    "sorl_thumbnail",
    "jrnl",
    "ssh_audit",
    "kalliope",
    "kivymd",
    "liquidctl",
    "grab",
    "boltons",
    "sumy",
    "sslyze",
    "napari",
    "beeswithmachineguns",
    "gita",
    "plover",
    "equinox",
    "scalene",
    "great_tables",
    "flake8_2",
    "eve",
    "hatch",
    "pyparsing",
    "mutagen",
    "parse",
    "quantstats",
    "rasterio",
    "jetson_stats",
    "scikit_plot",
    "filterpy",
    "faust",
    "spiffworkflow",
    "sickchill",
    "colorama",
    "hangups",
    "macast",
    "graphviz",
]

# Local directories for different output types.
LOCAL_COMMIT_DATA_ROOT = OUTPUT_ROOT / "commit_data"
LOCAL_PR_COMMIT_DATA_ROOT = OUTPUT_ROOT / "commit_data_pr"
LOCAL_TEST_DATA_ROOT = OUTPUT_ROOT / "test_data"
LOCAL_PR_TEST_DATA_ROOT = OUTPUT_ROOT / "test_data_pr"

# Datasets built from executions (e.g., for training/eval).
LOCAL_REPO_DATASETS_ROOT = OUTPUT_ROOT / "repo_datasets"

for repo_str_name in repo_str_names:
    upper_name = repo_str_name.upper()

    # Location of the upstream git clone for this repository.
    globals()[upper_name + "_DIR"] = UPSTREAM_REPOS_ROOT / repo_str_name

    commit_data_dir = LOCAL_COMMIT_DATA_ROOT / repo_str_name
    globals()["LOCAL_" + upper_name + "_COMMIT_DATA_DIR"] = commit_data_dir

    pr_commit_data_dir = LOCAL_PR_COMMIT_DATA_ROOT / repo_str_name
    globals()["LOCAL_" + upper_name + "_PR_COMMIT_DATA_DIR"] = pr_commit_data_dir

    globals()[upper_name + "_COMMIT_DATA_DIR"] = (
        EDITS_DIR / "commit_data" / repo_str_name
    )

    test_data_dir = LOCAL_TEST_DATA_ROOT / repo_str_name
    globals()[upper_name + "_TEST_DATA_DIR"] = test_data_dir

    pr_test_data_dir = LOCAL_PR_TEST_DATA_ROOT / repo_str_name
    globals()[upper_name + "_PR_TEST_DATA_DIR"] = pr_test_data_dir

# ## sympy
# SYMPY_DIR = Path("sympy")

# LOCAL_SYMPY_COMMIT_DATA_DIR = Path("commit_data/sympy")
# SYMPY_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "sympy"
# LOCAL_SYMPY_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# SYMPY_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# SYMPY_TEST_DATA_DIR = Path("test_data/sympy")
# SYMPY_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# BASE_SYMPY_DOCKERFILE = Path(
#     "src/r2e_edits/sympy_analysis/sympy_dockerfiles/parameterized_dockerfile.txt"
# )

# ## pandas
# PANDAS_DIR = Path("pandas")

# LOCAL_PANDAS_COMMIT_DATA_DIR = Path("commit_data/pandas")
# PANDAS_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "pandas"
# LOCAL_PANDAS_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# PANDAS_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# PANDAS_TEST_DATA_DIR = Path("test_data/pandas")
# PANDAS_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ## numpy
# NUMPY_DIR = Path("numpy")

# LOCAL_NUMPY_COMMIT_DATA_DIR = Path("commit_data/numpy")
# NUMPY_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "numpy"
# LOCAL_NUMPY_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# NUMPY_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# NUMPY_TEST_DATA_DIR = Path("test_data/numpy")
# NUMPY_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ## scrapy
# SCRAPY_DIR = Path("scrapy")

# LOCAL_SCRAPY_COMMIT_DATA_DIR = Path("commit_data/scrapy")
# SCRAPY_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "scrapy"
# LOCAL_SCRAPY_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# SCRAPY_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# SCRAPY_TEST_DATA_DIR = Path("test_data/scrapy")
# SCRAPY_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ## tornado
# TORNADO_DIR = Path("tornado")

# LOCAL_TORNADO_COMMIT_DATA_DIR = Path("commit_data/tornado")
# TORNADO_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "tornado"
# LOCAL_TORNADO_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# TORNADO_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# TORNADO_TEST_DATA_DIR = Path("test_data/tornado")
# TORNADO_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ## statsmodels
# STATSMODELS_DIR = Path("statsmodels")

# LOCAL_STATSMODELS_COMMIT_DATA_DIR = Path("commit_data/statsmodels")
# STATSMODELS_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "statsmodels"
# LOCAL_STATSMODELS_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# STATSMODELS_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# STATSMODELS_TEST_DATA_DIR = Path("test_data/statsmodels")
# STATSMODELS_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ## pillow
# PILLOW_DIR = Path("Pillow")

# LOCAL_PILLOW_COMMIT_DATA_DIR = Path("commit_data/pillow")
# PILLOW_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "pillow"
# LOCAL_PILLOW_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# PILLOW_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# PILLOW_TEST_DATA_DIR = Path("test_data/pillow")
# PILLOW_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ## pyramid
# PYRAMID_DIR = Path("pyramid")

# LOCAL_PYRAMID_COMMIT_DATA_DIR = Path("commit_data/pyramid")
# PYRAMID_COMMIT_DATA_DIR = EDITS_DIR / "commit_data" / "pyramid"
# LOCAL_PYRAMID_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)
# PYRAMID_COMMIT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# PYRAMID_TEST_DATA_DIR = Path("test_data/pyramid")
# PYRAMID_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)
