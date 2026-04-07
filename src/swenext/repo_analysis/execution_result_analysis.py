from enum import Enum
from pathlib import Path
from pydantic import BaseModel

from r2e.paths import REPOS_DIR
from swenext.repo_analysis.execution_log_parser import parse_log_fn


class CommitExecutionType(str, Enum):
    FAIL_AT_SETUP = "FAIL_AT_SETUP"
    FAIL_AT_TEST_RUN = "FAIL_AT_TEST_RUN"
    NEW_COMMIT_WORSE = "NEW_COMMIT_WORSE"
    NEW_COMMIT_SAME = "NEW_COMMIT_NOT_BETTER"
    NEW_COMMIT_BETTER = "NEW_COMMIT_BETTER"


class ExecutionResult(BaseModel):
    repo_name: str
    new_commit_hash: str

    test_file_codes: list[str]
    test_file_names: list[str]
    # Preferred: original repo-relative paths for the test files whose contents
    # are stored in test_file_codes. When present, runners should execute tests
    # at these paths (from the repo root) to preserve resource-relative logic
    # based on `__file__` / inspect.
    test_file_paths: list[str] = []

    setup_res_code: int
    setup_res_stdout: str
    setup_res_stderr: str

    new_commit_res_code: int = -1
    new_commit_res_stdout: str | None = None
    new_commit_res_stderr: str | None = None

    old_commit_res_code: int = -1
    old_commit_res_stdout: str | None = None
    old_commit_res_stderr: str | None = None

    @property
    def old_commit_res_stdout_truncated(self) -> str:
        if len(self.old_commit_res_stdout) < 1000:
            return self.old_commit_res_stdout
        return "[TRUNCATED]\n\n" + self.old_commit_res_stdout[-1000:]

    @property
    def new_commit_res_stdout_truncated(self) -> str:
        if len(self.new_commit_res_stdout) < 1000:
            return self.new_commit_res_stdout
        return "[TRUNCATED]\n\n" + self.new_commit_res_stdout[-1000:]

    @property
    def old_commit_log_parse(self) -> dict:
        return parse_log_fn(self.repo_name)(self.old_commit_res_stdout)

    @property
    def new_commit_log_parse(self) -> dict:
        return parse_log_fn(self.repo_name)(self.new_commit_res_stdout)

    @property
    def new_repo_dir(self) -> Path:
        return REPOS_DIR / self.repo_name / f"{self.repo_name}_{self.new_commit_hash}"

    def is_good_exec(self) -> tuple[CommitExecutionType, list[str]]:
        if self.setup_res_code != 0:
            return CommitExecutionType.FAIL_AT_SETUP, []
        old_test_parse = self.old_commit_log_parse
        new_test_parse = self.new_commit_log_parse

        # If either side produced no parsable tests, check for the common
        # "no tests collected / no tests ran / collected 0 items" cases. When
        # both commits clearly report that no tests were found, treat the
        # commit as "not better" rather than an execution failure, since there
        # is no behavioural signal to compare.
        if len(old_test_parse) == 0 or len(new_test_parse) == 0:
            combined_new_log = (self.new_commit_res_stdout or "") + "\n" + (
                self.new_commit_res_stderr or ""
            )
            combined_old_log = (self.old_commit_res_stdout or "") + "\n" + (
                self.old_commit_res_stderr or ""
            )
            no_tests_markers = (
                "no tests ran",
                "no tests collected",
                "collected 0 items",
            )
            new_has_no_tests = any(m in combined_new_log for m in no_tests_markers)
            old_has_no_tests = any(m in combined_old_log for m in no_tests_markers)

            if new_has_no_tests and old_has_no_tests:
                return CommitExecutionType.NEW_COMMIT_SAME, []

            return CommitExecutionType.FAIL_AT_TEST_RUN, []

        # Compare only on the intersection of test names; this makes the
        # classification robust to tests being added or removed between commits.
        old_keys = set(old_test_parse.keys())
        new_keys = set(new_test_parse.keys())
        common_keys = old_keys & new_keys

        # If there are no overlapping fully-qualified test names, the test
        # layout may have changed (files renamed, classes reorganised, etc.).
        # As a best-effort fallback, compare at the file level instead of at
        # the individual test-function level.
        if not common_keys:
            def file_key(name: str) -> str:
                # Extract the file component from e.g.
                # "tests/test_mod.py::TestClass::test_case".
                return name.split("::", 1)[0]

            old_files = {file_key(k) for k in old_keys}
            new_files = {file_key(k) for k in new_keys}
            common_files = old_files & new_files

            if not common_files:
                return CommitExecutionType.FAIL_AT_TEST_RUN, []

            file_improvements: list[str] = []

            for f in common_files:
                old_statuses = [
                    old_test_parse[k]
                    for k in old_keys
                    if file_key(k) == f
                ]
                new_statuses = [
                    new_test_parse[k]
                    for k in new_keys
                    if file_key(k) == f
                ]

                old_has_fail = any(s != "PASSED" for s in old_statuses)
                new_has_fail = any(s != "PASSED" for s in new_statuses)

                if old_has_fail and not new_has_fail:
                    file_improvements.append(f)
                elif not old_has_fail and new_has_fail:
                    # If any common file regresses, treat the whole commit as worse.
                    return CommitExecutionType.NEW_COMMIT_WORSE, []

            if file_improvements:
                return CommitExecutionType.NEW_COMMIT_BETTER, file_improvements

            return CommitExecutionType.NEW_COMMIT_SAME, []

        improvement_keys: list[str] = []

        for key in common_keys:
            if old_test_parse[key] == "PASSED":
                if new_test_parse[key] != "PASSED":
                    return CommitExecutionType.NEW_COMMIT_WORSE, []
            else:
                if new_test_parse[key] == "PASSED":
                    # NOTE: for parameterized tests we use
                    # the function name without the parameter
                    improvement_keys.append(key.split("[")[0])

        if improvement_keys:
            return CommitExecutionType.NEW_COMMIT_BETTER, improvement_keys

        return CommitExecutionType.NEW_COMMIT_SAME, improvement_keys

    def find_improved_tests_formatted(self) -> str:
        _, improved_fn_list = self.is_good_exec()
        if not improved_fn_list:
            return "No improvements found"
        output = ""
        for fn in set(improved_fn_list):
            output += f"- {fn}\n"
        return output
