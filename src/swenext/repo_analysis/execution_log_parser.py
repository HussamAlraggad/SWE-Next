import re


def parse_log_pytest(log: str | None) -> dict[str, str]:
    """
    Parser for test logs generated with Sympy framework

    Args:
        log (str): log content
    Returns:
        dict: test case to test status mapping
    """
    if log is None:
        return {}
    test_status_map: dict[str, str] = {}

    # Prefer the explicit "short test summary info" section when present,
    # since it is compact and consistent across pytest versions.
    if "short test summary info" in log:
        summary = log.split("short test summary info", 1)[1]
        lines = summary.strip().split("\n")
    else:
        # Fallback: scan the whole log for lines that look like
        #   PASSED tests/test_mod.py::TestClass::test_case
        #   FAILED tests/test_mod.py::test_func - AssertionError: ...
        # This makes the parser robust to pytest output variations where
        # the "short test summary info" block is missing.
        lines = log.splitlines()

    for line in lines:
        # Normalise whitespace for simple substring checks.
        stripped = line.strip()
        if not stripped:
            continue

        status = None
        if "PASSED" in stripped:
            status = "PASSED"
        elif "FAILED" in stripped:
            status = "FAILED"
        elif "ERROR" in stripped:
            status = "ERROR"

        if status is None:
            continue

        test_name: str

        if "::" in stripped:
            # Usual pytest format: STATUS path::TestClass::test_name - message
            core = stripped.split("::", 1)[1]
            test_name = core.split(" - ")[0]
        else:
            # Fallback for summary lines like:
            #   ERROR tests/unit/test_sqs.py
            #   FAILED tests/test_mod.py - AssertionError: ...
            parts = stripped.split()
            try:
                idx = parts.index(status)
            except ValueError:
                idx = 0
            if len(parts) > idx + 1:
                test_name = " ".join(parts[idx + 1 :]).split(" - ")[0]
            else:
                test_name = stripped

        test_status_map[test_name] = status
    return test_status_map


def parse_log_fn(repo_name: str):
    if repo_name == "sympy":
        return parse_log_pytest
    if repo_name == "pandas":
        return parse_log_pytest
    if repo_name == "pillow":
        return parse_log_pytest
    if repo_name == "scrapy":
        return parse_log_pytest
    if repo_name == "pyramid":
        return parse_log_pytest
    if repo_name == "tornado":
        return parse_log_pytest
    if repo_name == "datalad":
        return parse_log_pytest
    if repo_name == "aiohttp":
        return parse_log_pytest
    if repo_name == "coveragepy":
        return parse_log_pytest
    if repo_name == "numpy":
        return parse_log_pytest
    if repo_name == "orange3":
        return parse_log_pytest
    else:
        return parse_log_pytest

    raise ValueError(f"Parser for {repo_name} not implemented")


# Function to remove ANSI escape codes
def decolor_dict_keys(key):
    decolor = lambda key: re.sub(r"\u001b\[\d+m", "", key)
    return {decolor(k): v for k, v in key.items()}


if __name__ == "__main__":
    log = """
============================================================== test session starts ===============================================================
platform linux -- Python 3.8.20, pytest-8.3.3, pluggy-1.5.0
rootdir: /home/gcpuser/buckets/local_repoeval_bucket/repos/sympy_003029fe443c6c234775a2517f0d40b9d62dc40b
collected 22 items                                                                                                                               

r2e_tests/test_1.py .....F................                                                                                                 [100%]

==================================================================== FAILURES ====================================================================
______________________________________________________ test_Idx_inequalities_current_fails _______________________________________________________

    @XFAIL
    def test_Idx_inequalities_current_fails():
        i14 = Idx("i14", (1, 4))
    
>       assert S(5) >= i14

r2e_tests/test_1.py:139: 
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 

self = 5 >= i14

    def __nonzero__(self):
>       raise TypeError("cannot determine truth value of Relational")
E       TypeError: cannot determine truth value of Relational

sympy/core/relational.py:195: TypeError

During handling of the above exception, another exception occurred:

    def wrapper():
        try:
            func()
        except Exception as e:
            message = str(e)
            if message != "Timeout":
>               raise XFail(get_function_name(func))
E               sympy.utilities.pytest.XFail: test_Idx_inequalities_current_fails

sympy/utilities/pytest.py:121: XFail
================================================================ warnings summary ================================================================
sympy/core/basic.py:3
  /home/gcpuser/buckets/local_repoeval_bucket/repos/sympy_003029fe443c6c234775a2517f0d40b9d62dc40b/sympy/core/basic.py:3: DeprecationWarning: Using or importing the ABCs from 'collections' instead of from 'collections.abc' is deprecated since Python 3.3, and in 3.10 it will stop working
    from collections import Mapping

sympy/plotting/plot.py:28
  /home/gcpuser/buckets/local_repoeval_bucket/repos/sympy_003029fe443c6c234775a2517f0d40b9d62dc40b/sympy/plotting/plot.py:28: DeprecationWarning: Using or importing the ABCs from 'collections' instead of from 'collections.abc' is deprecated since Python 3.3, and in 3.10 it will stop working
    from collections import Callable

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
===================================================================== PASSES =====================================================================
============================================================ short test summary info =============================================================
PASSED r2e_tests/test_1.py::test_Idx_construction
PASSED r2e_tests/test_1.py::test_Idx_properties
PASSED r2e_tests/test_1.py::test_Idx_bounds
PASSED r2e_tests/test_1.py::test_Idx_fixed_bounds
PASSED r2e_tests/test_1.py::test_Idx_inequalities
PASSED r2e_tests/test_1.py::test_Idx_func_args
PASSED r2e_tests/test_1.py::test_Idx_subs
PASSED r2e_tests/test_1.py::test_IndexedBase_sugar
PASSED r2e_tests/test_1.py::test_IndexedBase_subs
PASSED r2e_tests/test_1.py::test_IndexedBase_shape
PASSED r2e_tests/test_1.py::test_Indexed_constructor
PASSED r2e_tests/test_1.py::test_Indexed_func_args
PASSED r2e_tests/test_1.py::test_Indexed_subs
PASSED r2e_tests/test_1.py::test_Indexed_properties
PASSED r2e_tests/test_1.py::test_Indexed_shape_precedence
PASSED r2e_tests/test_1.py::test_complex_indices
PASSED r2e_tests/test_1.py::test_not_interable
PASSED r2e_tests/test_1.py::test_Indexed_coeff
PASSED r2e_tests/test_1.py::test_differentiation
PASSED r2e_tests/test_1.py::test_indexed_series
PASSED r2e_tests/test_1.py::test_indexed_is_constant
FAILED r2e_tests/test_1.py::test_Idx_inequalities_current_fails - sympy.utilities.pytest.XFail: test_Idx_inequalities_current_fails
==================================================== 1 failed, 21 passed, 2 warnings in 0.57s ===================================================="""

    print(parse_log_pytest(log))
