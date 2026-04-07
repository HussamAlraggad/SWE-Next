import ast

from r2e.pat.ast.explorer import build_ast, find_def_in_ast
try:
    from r2e.llms import LLMArgs, LLMCompletions
except ImportError:
    # Lightweight fallbacks so the rest of the pipeline can run
    # without the full upstream r2e package.
    import os
    import time
    from typing import Any
    from pathlib import Path

    import litellm
    from pydantic import BaseModel, Field

    def _strip_quotes(v: str) -> str:
        v = v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            return v[1:-1]
        return v

    _DOTENV_CACHE: dict[str, str] = {}

    def _dotenv_candidates() -> list[Path]:
        candidates: list[Path] = []
        env_hint = (
            os.environ.get("PR_PIPELINE_ENV_PATH")
            or os.environ.get("PR_PIPELINE_ENV_PATH_EFFECTIVE")
            or os.environ.get("R2EGYM_DOTENV_PATH")
        )
        if env_hint:
            try:
                candidates.append(Path(env_hint))
            except Exception:
                pass
        try:
            candidates.append(Path(__file__).resolve().parents[3] / ".env")
        except Exception:
            pass
        try:
            cwd = Path.cwd().resolve()
            # Also walk a few parents (common when running under outputs/repos/<repo>/...)
            for p in [cwd, *cwd.parents[:6]]:
                candidates.append(p / ".env")
        except Exception:
            pass

        # De-dupe while preserving order.
        seen: set[str] = set()
        uniq: list[Path] = []
        for p in candidates:
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            uniq.append(p)
        return uniq

    def _read_dotenv_value(var: str) -> str | None:
        """
        Read `var` from the first available dotenv candidate. Last assignment wins
        within a file. Returns None if not found.
        """
        if var in _DOTENV_CACHE:
            v = _DOTENV_CACHE[var]
            return v or None

        for env_path in _dotenv_candidates():
            if not env_path.is_file():
                continue
            try:
                found: str | None = None
                for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("export "):
                        line = line[len("export ") :].strip()
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if k != var:
                        continue
                    v = _strip_quotes(v).replace("\r", "").strip()
                    found = v
                if found:
                    _DOTENV_CACHE[var] = found
                    return found
            except Exception:
                continue

        _DOTENV_CACHE[var] = ""
        return None

    def _maybe_load_dotenv_keys_if_missing(keys: list[str]) -> None:
        """
        Best-effort: if critical API keys are missing from the environment,
        try to read them from a project-local `.env`.

        This makes multiprocessing + subprocess invocations more robust when
        `.env` was sourced without exporting, or when a worker starts with a
        stripped environment.
        """
        missing = [k for k in keys if not (os.environ.get(k) or "").strip()]
        if not missing:
            return

        try:
            for k in missing:
                v = _read_dotenv_value(k)
                if v:
                    os.environ[k] = v
        except Exception:
            pass
        return

    class LLMArgs(BaseModel):
        model_name: str = Field("gpt-5-mini")
        max_tokens: int = Field(4096, ge=1)
        temperature: float = Field(0.0, ge=0.0)

    class LLMCompletions:
        @staticmethod
        def get_llm_completions(args: Any, payloads: list[list[dict[str, str]]]):
            """
            Minimal LiteLLM-backed implementation compatible with the upstream
            r2e.llms API used by build_syn_issue.

            Returns a nested list shaped like: [[completion_text], ...]
            """
            model = getattr(args, "model_name", None) or getattr(args, "llm_name", None) or "gpt-5-mini"
            max_tokens = int(getattr(args, "max_tokens", 4096) or 4096)
            temperature = float(getattr(args, "temperature", 0.0) or 0.0)

            # Respect optional base URL overrides if present.
            base_url = (
                os.environ.get("LLM_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or os.environ.get("OPENAI_API_BASE")
            )

            timeout_s = float(os.environ.get("R2EGYM_SYN_ISSUE_TIMEOUT_SECS", "120"))

            # Reduce noisy LiteLLM provider/debug banners on recoverable errors.
            # (They can still appear for some exceptions depending on LiteLLM version.)
            try:
                litellm.set_verbose = False
            except Exception:
                pass
            try:
                litellm.suppress_debug_info = True
            except Exception:
                pass

            out: list[list[str]] = []
            for messages in payloads:
                _maybe_load_dotenv_keys_if_missing(
                    [
                        "OPENAI_API_KEY",
                        "OPENAI_API_BASE",
                        "OPENAI_BASE_URL",
                        "LLM_BASE_URL",
                    ]
                )
                kwargs: dict[str, Any] = {}
                model_l = str(model).lower()
                if "o3" not in model_l and "o4" not in model_l:
                    # LiteLLM/OpenAI GPT-5 currently only supports temperature=1.
                    if "gpt-5" in model_l and temperature != 1:
                        temperature = 1
                    kwargs["temperature"] = temperature

                start = time.time()

                def _token_kw(m: str) -> dict[str, Any]:
                    """
                    OpenAI has multiple "chat" parameter shapes depending on the
                    model family. In particular, GPT-5 rejects `max_tokens` and
                    requires `max_completion_tokens`.
                    """
                    ml = str(m).lower()
                    # GPT-5 and reasoning models typically use max_completion_tokens.
                    if "gpt-5" in ml or ml.startswith(("openai/gpt-5", "gpt-5")) or ml.startswith(("openai/o", "o1", "o3", "o4")):
                        return {"max_completion_tokens": max_tokens}
                    return {"max_tokens": max_tokens}

                def _call(m: str):
                    # Be explicit about API key injection. Some LiteLLM versions/providers
                    # cache clients early; passing `api_key` avoids subtle env propagation bugs.
                    api_key = None
                    ml = str(m).lower()
                    if ml.startswith("openai/") or ml.startswith("gpt-") or ml.startswith(("o1", "o3", "o4")):
                        api_key = (os.environ.get("OPENAI_API_KEY") or "").strip() or _read_dotenv_value("OPENAI_API_KEY") or None
                        if api_key and not os.environ.get("OPENAI_API_KEY"):
                            os.environ["OPENAI_API_KEY"] = api_key
                    return litellm.completion(
                        model=m,
                        messages=messages,
                        timeout=timeout_s,
                        base_url=(base_url or None),
                        api_key=api_key,
                        **_token_kw(m),
                        **kwargs,
                    )

                model_candidates: list[str] = [str(model)]
                # Older LiteLLM versions may require explicit provider prefixes.
                # Prefer the provider-prefixed form first to avoid "Provider List" banners.
                if isinstance(model, str) and "/" not in model and model.startswith("gpt-"):
                    model_candidates = [f"openai/{model}", model]

                # Some environments may not have access to newer model variants.
                # When gpt-5.1-mini is unavailable, fall back to gpt-5-mini and then gpt-4.1-mini.
                normalized = str(model).removeprefix("openai/")
                if normalized == "gpt-5.1-mini":
                    model_candidates.extend(["openai/gpt-5-mini", "openai/gpt-4.1-mini"])

                last_exc: Exception | None = None
                resp = None
                for m in model_candidates:
                    try:
                        resp = _call(m)
                        break
                    except Exception as e:
                        last_exc = e
                        msg = str(e)
                        # If the provider isn't recognized for this model string, keep trying.
                        if "LLM Provider NOT provided" in msg:
                            continue
                        # If the model doesn't exist / no access, try the next fallback.
                        if "model_not_found" in msg or "does not exist or you do not have access" in msg:
                            continue
                        raise
                if resp is None:
                    assert last_exc is not None
                    raise last_exc
                _ = time.time() - start
                text = resp["choices"][0]["message"]["content"]
                out.append([text])
            return out
from swenext.commit_models.diff_classes import ParsedCommit
from swenext.repo_analysis.issues import random_issue_combination
from swenext.repo_analysis.parse_pytest import parse_pytest_output
from swenext.repo_analysis.execution_result_analysis import ExecutionResult
from swenext.repo_analysis.repo_analysis_args import RepoAnalysisTestExtractArgs


def extract_issue(model_output: str):
    if "[ISSUE]" in model_output:
        model_output = model_output.split("[ISSUE]")[1]
    return model_output.split("[/ISSUE]")[0].strip()


pull_classes_repos = [
    "coveragepy",
]


def extract_test_fn(execution_result: ExecutionResult):
    improved_fn_names = execution_result.is_good_exec()[1]
    improved_fn_names = [fn.split(".")[-1] for fn in improved_fn_names]

    relevant_test_code = "```python"

    for improved_fn_name in improved_fn_names[:3]:
        for test_file_code in execution_result.test_file_codes:
            if improved_fn_name in test_file_code:
                ## TODO: slice the function from the test file
                improved_fn_ast = find_def_in_ast(
                    build_ast(test_file_code), improved_fn_name
                )
                if improved_fn_ast is None:
                    continue
                try:
                    improved_fn_code = ast.unparse(improved_fn_ast)
                    if (
                        "self." in improved_fn_code
                        or execution_result.repo_name in pull_classes_repos
                    ):
                        ##  likely a class and uses parent (particularly in coveragepy)
                        if (
                            isinstance(improved_fn_ast, ast.FunctionDef)
                            and improved_fn_ast.parent is not None
                            and isinstance(improved_fn_ast.parent, ast.ClassDef)
                        ):
                            class_code = ast.unparse(improved_fn_ast.parent)
                            if len(class_code) < 20000:
                                improved_fn_code = (
                                    class_code
                                    + f"\n\n### THE CHANGED FUNCTION IS {improved_fn_ast.name} above\n"
                                )
                    if improved_fn_code not in relevant_test_code:
                        relevant_test_code += f"\n{improved_fn_code}\n"
                except Exception as e:
                    print(repr(e))

    relevant_test_code += "```"
    return relevant_test_code


def extract_test_fn_old_asserts(execution_result: ExecutionResult):
    improved_fn_names = execution_result.is_good_exec()[1]

    stdout_assert_parse_map = parse_pytest_output(
        execution_result.old_commit_res_stdout
    )
    relevant_test_code = "```pytest"

    for improved_fn_name in improved_fn_names[:3]:
        relevant_test_code += (
            "\n\n" + "=" * 80 + "\n" + improved_fn_name + "\n" + "=" * 80 + "\n\n"
        )
        truncated_assert = stdout_assert_parse_map.get(improved_fn_name)
        if truncated_assert is None:
            continue
        if len(truncated_assert) > 8000:
            truncated_assert = (
                truncated_assert[:3500]
                + "\n\n...TRUNCATED...\n\n"
                + truncated_assert[-3500:]
            )
        relevant_test_code += truncated_assert
    relevant_test_code += "```"
    return relevant_test_code


ISSUE_INSTRUCTIONS = """
As you are trying to generate synthetic issues, you will follow these guidelines

1. Keep the issue concise and informative.
2. Describe the failing test, including the input that causes the failure, the nature of the failure, and the expected behavior. Do NOT mention test functions or files directly. Do NOT mention pytest, hypothesis, or other testing frameworks.
3. Do not reveal the solution to the problem in the issue. Only describe the bug and the expected behavior.
4. If there are multiple failing tests, focus on the most informative one or a subset that best describes the general nature of the failure.
5. Describe the expected output of the failing test:
   - For errors, describe the error message.
   - For failing tests, mention what is supposed to happen. If the expected output is large and complex, describe the difference between the current and expected output instead of directly copying it (as human might do). Do NOT use assert statment is issue text, you are not writing test cases. 
6. Write the issue as a human would, using simple language without excessive formatting.
7. Use concrete terms to describe the nature of the failure. Avoid vague terms like "specific output" or "certain data".
8. INCLUDE test code to describe the bug but keep it brief and relevant. Truncate or simplify tests longer than 5-6 lines.
9. Do not mention external files unless absolutely necessary.
10. Format code snippets using triple backticks (```).

Before drafting the issue, analyze the following 
- Identify and quote key parts of the commit details and test results.
- What is the main problem highlighted by the test results?
- What is the expected behavior?
- What is the actual behavior or error message?
- How can you describe the issue concisely while providing enough information for developers to understand and investigate?
- Envision yourself as a human stumbling upon this bug. Provide the bug report from that perspective. Focus on clarity and naturalness in your writing.

After your analysis, draft the GitHub issue enclosed in [ISSUE] [/ISSUE] tags. The issue should include:
1. A clear and concise title (choose the best one from your brainstormed list)
2. A description of the problem 
    2.1 ensure adding a detailed example buggy code with sufficient explaintation
    2.2 ensure the example buggy code is natural, it should resemble a unittest, it should not have assertions 
    2.3 add details about the test scaffolding if necessary
3. Expected behavior
4. Actual behavior or error message

IMPORTANT: Strictly follow the above guidelines and use the provided test execution results to write the issue. Draw inspiration from the examples provided and make sure to provide good concise and natural issues. Remember to write the issue as a human would, focusing on clarity and relevance. For naturalness, envi

"""


def get_prompt(
    commit: ParsedCommit,
    execution_result: ExecutionResult,
    issues: str | None = None,
) -> tuple[str, str]:
    """
    Builds a synthetic issue for the given commit and execution result.
    It provides LLM with
        - commit hash
        - commit message
        - commit patch (w/o test file)
        - truncated stdouts (last 1000 characters)
        - improved test function names
        - improved test function codes
        - improved test function old assertion failures

    NOTE: that for pandas or repos with parameterized tests we use only one parametrized instance (split on `[`)
    """

    if issues is None:
        issues = random_issue_combination()

    prompt = f"""You are an expert software engineer tasked with creating informative GitHub issues based on commit details and test results. These issues will be used to help junior developers and machine learning systems understand the motivation behind commits. Your goal is to create concise, clear, and realistic issues that highlight bugs without revealing solutions.
    
The commit hash is {commit.new_commit_hash}. 
The commit message is: {commit.commit_message}.

The commit patch is:
```diff
{commit.get_patch(test_file=False)}. 
```

Additionally, we can write the following tests to check the correctness of the commit:
```diff
{commit.get_patch(non_test_file=False)}.
```


These tests detect the difference between the old and new commit. Particularly,

following is the execution result on the old commit:
{execution_result.old_commit_res_stdout_truncated}

following is the execution result on the new commit:
{execution_result.new_commit_res_stdout_truncated}

More specifically, the following tests that failed in the old commit now pass in the new commit:
{execution_result.find_improved_tests_formatted()}

Full test functions:
{extract_test_fn(execution_result)}

Incorrect test function outputs (failing assertion / errors from before):
{extract_test_fn_old_asserts(execution_result)}


Example Issues:

{issues}

{ISSUE_INSTRUCTIONS}
"""
    return prompt


def build_syn_issue(
    commit: ParsedCommit,
    execution_result: ExecutionResult,
    args: RepoAnalysisTestExtractArgs,
    issues: str | None = None,
    do_llm: bool = False,
) -> tuple[str, str]:
    prompt = get_prompt(commit, execution_result, issues)
    if not do_llm:
        return prompt, "BLANK", "BLANK"
    payload = [
        {"role": "user", "content": prompt},
    ]

    model_output = LLMCompletions.get_llm_completions((args), [payload])[0][0]

    issue = extract_issue(model_output)
    return prompt, model_output, issue
