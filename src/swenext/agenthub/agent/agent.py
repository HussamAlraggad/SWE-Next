import os
import re
import copy
import yaml
import json
import time
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel

import litellm
from openai import OpenAI

from swenext.agenthub.action import Action
from swenext.agenthub.utils.log import get_logger
from swenext.agenthub.environment.env import RepoEnv
from swenext.agenthub.runtime.docker import DockerRuntime
from swenext.agenthub.trajectory import TrajectoryStep, Trajectory
from anthropic import Anthropic, AnthropicVertex  # Add Anthropic Vertex import
from swenext.agenthub.tools import (
    r2egym_bash_execute_tool,
    search_tool,
    file_editor,
    finish_tool,
    str_replace_editor_tool,
    execute_bash_tool,
    submit_tool,
)

import traceback
logger = get_logger(__name__)  # Logger for this module

# Default hard cap for prompt length. The effective cap is set per-run from
# `max_token_limit` (see `Agent.run`) and can also be overridden via env.
DEFAULT_MAX_CONTEXT_TOKENS = 65536


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except Exception:
        return default


def _truncate_text_middle(text: str, *, max_chars: int, head_chars: int) -> str:
    """
    Truncate long text by keeping a head+tail slice and inserting a marker.
    Intended to cap tool outputs copied into the LLM conversation history.
    """
    if max_chars <= 0:
        return text
    if len(text) <= max_chars:
        return text

    head_chars = max(0, min(head_chars, max_chars))
    marker = f"\n\n... [truncated {len(text) - max_chars} chars] ...\n\n"
    tail_chars = max_chars - head_chars - len(marker)
    if tail_chars <= 0:
        # Fallback: keep only the head if marker doesn't fit.
        return text[:max_chars]
    return text[:head_chars] + marker + text[-tail_chars:]

##############################################################################
# AgentArgs Dataclass
##############################################################################
@dataclass
class AgentArgs:
    system_prompt: str
    instance_prompt: str
    command_files: List[Path]
    llm_name: str
    llm_base_url: Optional[str] = "http://localhost:8000/v1"  # None
    demo_file: Optional[Path] = None
    use_demo: Optional[bool] = False
    other_args: Optional[Dict[str, Any]] = None  # To handle extra configurations

    @classmethod
    def from_yaml(cls, yaml_path: Path) -> "AgentArgs":
        with open(yaml_path, "r") as file:
            config = yaml.safe_load(file)
        return cls(**config)


##############################################################################
# Agent Class
##############################################################################
class Agent:
    """Agent handles the behavior of the model and how it interacts with the environment."""

    def __init__(self, name: str, args: AgentArgs, logger=None):
        self.name = name
        self.args = args
        # self.trajectory_steps: List[TrajectoryStep] = []
        if logger is None:
            self.logger = get_logger(name)  # initialize logger from the agent name
        else:
            self.logger = logger
        self.llm_name = args.llm_name
        self.llm_model_for_litellm = self._litellm_model_name()

        llm_name_l = (self.llm_name or "").lower()
        env_base_url = os.environ.get("LLM_BASE_URL")
        # LLM base URL routing:
        # - For hosted vLLM / OpenAI-compatible endpoints: honour LLM_BASE_URL.
        # - For real OpenAI models (prefix `openai/`): only use LLM_BASE_URL when
        #   it points to localhost, to avoid accidentally routing API calls through
        #   an unrelated remote vLLM.  Override with
        #   R2EGYM_ALLOW_REMOTE_LLM_BASE_URL_FOR_OPENAI=1.
        # - MiniMax official endpoint (best-effort default): https://api.minimax.chat/v1
        self.llm_base_url = None
        if env_base_url:
            base = env_base_url.strip()
            base_l = base.lower()
            is_local = base_l.startswith(("http://localhost", "http://127.0.0.1", "http://0.0.0.0"))
            allow_remote_openai = (
                os.environ.get("R2EGYM_ALLOW_REMOTE_LLM_BASE_URL_FOR_OPENAI") == "1"
            )
            if "hosted_vllm" in llm_name_l:
                self.llm_base_url = base
            elif llm_name_l.startswith("openai/"):
                if is_local or allow_remote_openai:
                    self.llm_base_url = base
        elif "minimax" in llm_name_l:
            self.llm_base_url = os.environ.get("LLM_BASE_URL") or "https://api.minimax.chat/v1"

        # Convenience: accept Anthropic keys under common alternative env vars.
        if ("claude" in llm_name_l) or llm_name_l.startswith("anthropic/"):
            if not os.environ.get("ANTHROPIC_API_KEY"):
                if os.environ.get("ANTHROPIC_AUTH_TOKEN"):
                    os.environ["ANTHROPIC_API_KEY"] = os.environ["ANTHROPIC_AUTH_TOKEN"]
                elif os.environ.get("CLAUDE_API_KEY"):
                    os.environ["ANTHROPIC_API_KEY"] = os.environ["CLAUDE_API_KEY"]
        self.system_prompt_template = args.system_prompt
        self.instance_prompt_template = args.instance_prompt
        self.command_files = args.command_files
        self.other_args = args.other_args or {}
        self.logger.info(f"Initialized Agent: {name} with LLM: {args.llm_name}")
        self.max_retries = self.other_args.get("max_retries", 5)
        self.llm_timeout = self.other_args.get("timeout", 3000)
        # Initialized in `run()`, but set a safe default for direct `model_query()` calls.
        self.use_fn_calling = False
        # Prompt-length guardrail used by `model_query()`. Updated in `run()`.
        self.max_context_tokens = _env_int(
            "R2EGYM_MAX_CONTEXT_TOKENS",
            _env_int("MAX_CONTEXT_LEN", DEFAULT_MAX_CONTEXT_TOKENS),
        )

    def _truncate_observation_for_history(self, obs: str) -> str:
        max_chars = _env_int("R2EGYM_OBS_MAX_CHARS", 20000)
        # Keep most of the beginning (it contains exit code + the "top" of output).
        head_chars = _env_int("R2EGYM_OBS_HEAD_CHARS", int(max_chars * 0.7))
        return _truncate_text_middle(obs, max_chars=max_chars, head_chars=head_chars)

    def prepare_system_message(
        self, problem_statement: str, structure: str, command_docs: str, demo: str
    ) -> str:
        """Prepare the system prompt by filling in placeholders."""
        system_prompt = self.system_prompt_template.format(
            # problem_statement=problem_statement,
            # structure=structure,
            command_docs=command_docs,
            demo=demo,
        )
        return system_prompt

    def prepare_instance_prompt(
        self, agent_history: str, command_docs: str, steps_remaining: int
    ) -> str:
        """Prepare the instance prompt by filling in placeholders."""
        instance_prompt = self.instance_prompt_template.format(
            agent_history=agent_history,
            command_docs=command_docs,
        )
        # self.logger.info(isinstance(steps_remaining, int))
        # Add steps remaining message
        if steps_remaining > 0:
            stepcount_message = f"Steps Remaining: {steps_remaining}"
        else:
            stepcount_message = "You have reached the maximum number of steps. Please submit your answer NOW."
        instance_prompt += f"\n{stepcount_message}"
        self.logger.info(stepcount_message)  # Log the steps remaining message
        return instance_prompt

    def prepare_history_message(self, include_all_obs=False) -> str:
        """Prepare the agent's message history as a string."""
        history = ""
        for idx, step in enumerate(self.trajectory_steps):
            thought = step.thought
            action = step.action
            observation = step.observation
            # history += f'THOUGHT:\n```\n{thought}\n```\n'
            # history += f'ACTION:\n```\n{action}\n```\n'
            action_template = """
            {thought}
            ```
            {action}
            ```
            """
            history += action_template.format(thought=thought, action=action)
            if idx == len(self.trajectory_steps) - 1 or include_all_obs:
                history += f"\nOBSERVATION:\n```\n{observation}\n```\n"
            # add a separator
            history += "-" * 50 + "\n"
        return history

    def reset(self):
        """Reset the agent's trajectory."""
        self.trajectory_steps = []
        self.history = []

    def _litellm_model_name(self) -> str:
        """
        Normalize model names for LiteLLM provider detection.

        Handles bare model IDs like `claude-...` (adds `anthropic/` prefix)
        and MiniMax models (adds `openai/` prefix).
        """
        name = (self.llm_name or "").strip()
        name_l = name.lower()
        if "/" in name:
            return name
        if name_l.startswith("claude-") or name_l.startswith("claude_") or name_l.startswith("claude"):
            return f"anthropic/{name}"
        if "minimax" in name_l:
            return f"openai/{name}"
        return name

    def _count_tokens(self, messages: List[Dict[str, Any]]) -> int:
        """
        Counts the tokens for a list of messages using the litellm library.
        Adjust as needed depending on the model and library.
        """
        def _sanitize_for_token_counter(msgs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            # LiteLLM's token counter is strict about message schemas and can raise on
            # provider-specific keys (e.g. OpenAI `annotations: []`).
            sanitized: List[Dict[str, Any]] = []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                m2 = dict(m)
                # OpenAI may include `annotations: []` in assistant messages; this breaks
                # LiteLLM token_counter on some versions.
                if isinstance(m2.get("annotations"), list):
                    m2.pop("annotations", None)
                # Prompt caching fields are provider-specific.
                m2.pop("cache_control", None)
                # Drop other unexpected list/dict fields that are not part of common schemas.
                for k, v in list(m2.items()):
                    if k in ("tool_calls", "function_call"):
                        continue
                    if isinstance(v, (list, dict)):
                        m2.pop(k, None)
                sanitized.append(m2)
            return sanitized

        def _minimal_messages(msgs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                if not isinstance(role, str):
                    continue
                mm: Dict[str, Any] = {"role": role}
                if "content" in m and (m["content"] is None or isinstance(m["content"], str)):
                    mm["content"] = m["content"]
                if "name" in m and isinstance(m["name"], str):
                    mm["name"] = m["name"]
                if "tool_call_id" in m and isinstance(m["tool_call_id"], str):
                    mm["tool_call_id"] = m["tool_call_id"]
                out.append(mm)
            return out

        sanitized = _sanitize_for_token_counter(messages)
        for attempt, msgs in enumerate((sanitized, _minimal_messages(sanitized)), start=1):
            try:
                token_count = litellm.token_counter(model=self.llm_model_for_litellm, messages=msgs)
                self.logger.info(f"Total tokens in conversation: {token_count}")
                return int(token_count)
            except Exception as exc:
                # Best-effort: don't fail the agent loop on token counting.
                self.logger.debug(
                    f"LiteLLM token_counter failed (attempt {attempt}/2) for model={self.llm_name}: {exc}"
                )

        # Fall back: unknown token count; avoid crashing the agent loop.
        return 0

    def _supports_prompt_caching(self) -> bool:
        # LiteLLM prompt caching uses provider-specific fields like `cache_control`
        # which are not accepted by OpenAI-compatible endpoints.
        llm_name_lower = (self.llm_name or "").lower()
        llm_model_lower = (self.llm_model_for_litellm or "").lower()

        if "vertex" in llm_name_lower or "vertex" in llm_model_lower:
            return False

        return (
            llm_model_lower.startswith("anthropic/")
            or "anthropic" in llm_model_lower
            or "claude" in llm_name_lower
        )

    def model_query(
        self, messages: List[Dict[str, Any]], temperature: float = 0,
    ) -> Dict[str, Any]:
        """Query the LLM with the messages and measure execution time."""
        response = None
        retries = 0
        tools = None

        if self.use_fn_calling:
            if self.scaffold == "r2egym":
                tools = [search_tool, file_editor, r2egym_bash_execute_tool, finish_tool]
            elif self.scaffold == "openhands" or self.scaffold == "sweagent":
                tools = [str_replace_editor_tool, execute_bash_tool, submit_tool]
            if tools and self._supports_prompt_caching():
                self.logger.warning(f"using prompt caching for {self.llm_name}")
                # vertex is not supported yet: https://cloud.google.com/vertex-ai/generative-ai/docs/partner-models/claude-prompt-caching
                # litellm might need dev install with vertex: https://github.com/BerriAI/litellm/issues/6898
                # add prompt caching for anthropic
                tools[-1]["function"]["cache_control"] = {"type": "ephemeral"}
                breakpoints_remaining = 3  # remaining 1 for system/tool (above)
                for message in reversed(messages):
                    if message["role"] in ("user", "tool"):
                        if breakpoints_remaining > 0:
                            message["cache_control"] = {"type": "ephemeral"}
                            breakpoints_remaining -= 1
                        else:
                            break

        # Start timer
        start_time = time.time()
        # check if using locally hosted models
        # check if using locally hosted models
        using_local = "openai/" in self.llm_name or "hosted" in self.llm_name
        if using_local:
            litellm.api_key = None

        messages_ = copy.deepcopy(messages)
        total_tokens = self._count_tokens(messages_)
        max_context = int(getattr(self, "max_context_tokens", DEFAULT_MAX_CONTEXT_TOKENS))
        if total_tokens > max_context:
            logger.warning(f"Total tokens: {total_tokens} > {max_context}")
            raise ValueError(f"Total tokens: {total_tokens} > {max_context}")
        
        # query the model with retries
        disable_temperature = False
        while retries < self.max_retries:
            try:
                kwargs = {
                    "tool_choice": "none",
                    "function_call": None,
                }
                if tools:
                    kwargs = {}
                if (not disable_temperature) and "o3" not in self.llm_name and "o4" not in self.llm_name:
                    temp = temperature
                    llm_name_lower = (self.llm_name or "").lower()
                    llm_model_lower = (self.llm_model_for_litellm or "").lower()
                    if "gpt-5" in llm_name_lower or "gpt-5" in llm_model_lower:
                        if temp != 1 and temp != 1.0:
                            if not getattr(self, "_warned_gpt5_temp_override", False):
                                self.logger.warning(
                                    f"Overriding temperature={temp} -> 1 for {self.llm_name} (gpt-5 only supports temperature=1)"
                                )
                                setattr(self, "_warned_gpt5_temp_override", True)
                            temp = 1
                    kwargs["temperature"] = temp

                llm_name_lower = (self.llm_name or "").lower()
                api_key = None
                if "minimax" in llm_name_lower:
                    api_key = os.environ.get("MINIMAX_API_KEY") or os.environ.get("OPENAI_API_KEY")
                elif "openai/" in (self.llm_model_for_litellm or "").lower():
                    api_key = os.environ.get("OPENAI_API_KEY")
                if not api_key and (self.llm_base_url or "").startswith(("http://localhost", "http://127.0.0.1")):
                    api_key = "sk-local"

                response = litellm.completion(
                    model=self.llm_model_for_litellm,
                    tools=tools,
                    messages=messages_,
                    timeout=self.llm_timeout,
                    api_base=self.llm_base_url,
                    api_key=api_key,
                    # max_tokens=3000,
                    **kwargs,
                )
                self.logger.warning(f"Querying LLM complete")
                break
            except Exception as e:
                err_l = str(e).lower()
                if (
                    (not disable_temperature)
                    and ("temperature" in err_l)
                    and (
                        ("unsupported parameter" in err_l)
                        or ("not supported" in err_l)
                        or ("only supports" in err_l)
                    )
                ):
                    disable_temperature = True
                    self.logger.warning(
                        "Model rejected `temperature`; retrying without it. model=%s err=%s",
                        self.llm_model_for_litellm,
                        str(e),
                    )
                    continue
                self.logger.error(f"LLM query failed @ {retries}: {e}")
                retries += 1
                if "RateLimitError" in str(e):
                    time.sleep(60)
                if retries >= self.max_retries:
                    raise e

        # End timer, calculate total execution time, and include in response
        exec_time = time.time() - start_time
        return response, exec_time

    def parse_response(self, response: Dict[str, Any]) -> Tuple[str, Action]:
        """
        Parse the response from the LLM.
        """
        """
        Extracts:
        - thought: first thing in <think>...</think> block
        - action: the entire first <function=...></function> block
        Returns (thought, action).
        """
        # Regex to match (non-greedily) from `<think>` up to the first `</think>`
        pattern_thought = re.compile(r"(?s)(<think>.*?</think>)")
        pattern_action = re.compile(r"(?s)(<function=.*?</function>)")
        match_thought = pattern_thought.search(response)
        match_action = pattern_action.search(response)

        if match_thought:
            thought = match_thought.group(1)  # The entire <think>...</think> block
        else:
            thought = ""
        if match_action:
            action = match_action.group(1)  # The entire <function=...></function> block
        else:
            action = ""
        # Strip leading/trailing whitespace
        thought = thought.strip()
        action = action.strip()

        # convert action to Action object
        action = Action.from_string(action)

        return thought, action

    def parse_response_v2(self, response_text: str) -> Tuple[str, Action]:
        """
        Extracts:
        - thought: everything before the first <function=...> block
        - action: the entire first <function=...></function> block
        Returns (thought, action).
        """
        # Regex to match (non-greedily) from `<function=` up to the first `</function>`
        pattern = re.compile(r"(?s)(<function=.*?</function>)")
        match = pattern.search(response_text)

        if match:
            action = match.group(1)  # The entire <function=...></function> block
            thought = response_text[: match.start()]  # Everything before the block
        else:
            # If no match, treat entire text as "thought"
            thought = response_text
            action = ""

        # Strip leading/trailing whitespace
        thought = thought.strip()
        action = action.strip()

        # convert action to Action object
        action = Action.from_string(action)

        return thought, action

    def custom_parser(self, response):
        thought = response.choices[0].message.content
        if not thought:
            thought = ""

        try:
            function_name = response.choices[0].message.tool_calls[0].function.name
            parameters = json.loads(
                response.choices[0].message.tool_calls[0].function.arguments
            )
            action = Action(function_name=function_name, parameters=parameters)
        except:
            action = Action(function_name="", parameters={})

        return thought, action

    def run(
        self,
        env: "RepoEnv",  # env: RepoEnv
        use_fn_calling: bool = True,
        # step limits TODO: maybe add these limits in the agent args
        max_steps: int = 10,
        max_steps_absolute: int = 50,
        # token limits
        max_token_limit: int = 65536,  # 64k tokens
        # time limits
        max_exec_time: int = 90,  # 5 mins per env execution
        max_total_time: int = 5400,  # 90 minutes overall agent run limit (per sample)
        max_llm_time: int = 7200,  # 2 mins per LLM timeout (note this is per query exlcuding retries | not enforcing hard limit since llm might hit rate limits etc)
        # temperature
        temperature=0,
        # additional metadata e.g. for hints / additional inputs etc
        metadata: Optional[Dict[str, Any]] = {},
        scaffold: str = "r2egym",
    ):
        assert scaffold in ["r2egym", "openhands", "sweagent"], "Scaffold must be either r2egym or openhands or sweagent"
        self.scaffold = scaffold
        # Keep the model-query token guardrail aligned with the run configuration.
        # Allow overriding via env for ad-hoc experiments.
        self.max_context_tokens = _env_int("R2EGYM_MAX_CONTEXT_TOKENS", int(max_token_limit))
        # Cap the overall wall-clock time spent in the agent loop (per sample).
        # Allow overriding via env for ad-hoc experiments.
        max_total_time = _env_int("R2EGYM_MAX_TOTAL_TIME", int(max_total_time))
        # get the start time
        start_time = time.time()
        self.llm_timeout = max_llm_time

        llm_name_lower = (self.llm_name or "").lower()
        # Enable tool/function calling only for models we expect to support it.
        support_fn_calling = any(
            key in llm_name_lower for key in ("gpt", "sonnet", "o3", "o4", "minimax")
        ) and ("qwen" not in llm_name_lower)
        self.use_fn_calling = use_fn_calling and support_fn_calling
        self.logger.warning(f"Using fn calling: {self.use_fn_calling}")

        # Log the environment and agent
        self.logger.info(f"Running agent {self.name} in environment {env}.")

        # Reset the environment and the agent
        env.reset()
        env.add_commands(self.command_files)
        self.reset()

        # Prepare problem_statement and structure from the environment
        problem_statement = env.runtime.get_task_instruction()
        self.logger.info(f"Problem Statement: {problem_statement}")
        gt_patch = env.runtime.commit.get_patch(test_file=True, non_test_file=False)

        # get system and instance prompts
        system_prompt = self.system_prompt_template
        user_prompt = self.instance_prompt_template.format(
            problem_statement=problem_statement,
            gt_patch=gt_patch,
            # Images may use different repo roots (e.g. `/workspace` vs `/testbed`).
            # DockerRuntime auto-detects and stores the correct path in `repo_path`.
            working_dir=getattr(getattr(env, "runtime", None), "repo_path", "/testbed"),
            # base_commit=env.runtime.ds['base_commit'],
            test_patch_hint=metadata.get("test_patch_hint", ""),
            candidate_patch=metadata.get("candidate_patch", ""),
            candidate_patch_correctness=(
                "correct"
                if metadata.get("candidate_patch_correctness", False)
                else "incorrect"
            ),
        )
        self.logger.info(f"User Prompt: {user_prompt}")

        if self.args.use_demo:
            with open(self.args.demo_file, "r") as file:
                demo = file.read()
            user_prompt = f"{demo}\n\n{user_prompt}"
        self.logger.info(f"User Prompt with demo: {user_prompt}")

        # initialize the history
        self.history = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        # initialize the parameters
        obs = None
        done = False
        step_count = 0
        total_time_traj = 0
        self.trajectory_steps: List[TrajectoryStep] = []

        # agent loop
        while not done:
            # Prepare the agent's message history
            # self.logger.info(isinstance(steps_remaining, int))
            # Add steps remaining message
            steps_remaining = max_steps - step_count
            if steps_remaining > 0:
                stepcount_message = f"Steps Remaining: {steps_remaining}"
            else:
                stepcount_message = "You have reached the maximum number of steps. Please submit your answer NOW."
            self.history[-1][
                "content"
            ] += f"\n{stepcount_message}"
            self.logger.info(stepcount_message)

            # Query the LLM
            messages = copy.deepcopy(self.history)
            try:
                response, llm_exec_time = self.model_query(messages, temperature)
            except Exception as e:
                self.logger.error(f"Error querying LLM: {e}")
                self.logger.error(f"Error querying LLM: {traceback.format_exc()}")
                done = True
                exit_reason = "llm_query_error"
                break

            # Log total tokens in the response
            if hasattr(response, "usage"):
                usage = response.usage
                prompt_tokens = getattr(usage, "prompt_tokens", 0)
                completion_tokens = getattr(usage, "completion_tokens", 0)
                total_tokens = getattr(usage, "total_tokens", 0)

                prompt_tokens_details = getattr(usage, "prompt_tokens_details", None)
                self.logger.warning(f"Prompt Token Details: {prompt_tokens_details}")
                self.logger.info(
                    f"Prompt Tokens: {prompt_tokens}\nCompletion Tokens: {completion_tokens}\nTotal Tokens: {total_tokens}"
                )
            else:
                completion_tokens = -1
                prompt_tokens = -1
                total_tokens = -1
                total_tokens =  self._count_tokens(messages)
                self.logger.warning(
                    "No token usage information available in the response."
                )

            # Parse the LLM response to get 'thought' and 'action'
            self.response = response  # for debugging
            assistant_message = response.choices[0].message.content
            self.logger.info(f"Assistant's message:\n{assistant_message}\n")

            if self.use_fn_calling:
                thought, action = self.custom_parser(response)
            else:
                thought, action = self.parse_response(assistant_message)

            action_str = action.to_xml_string()
            self.logger.info(f"THOUGHT:\n{thought}\n")
            self.logger.info(f"ACTION:\n{action.to_bashcmd()}\n")

            # Send the action to the environment
            try:
                obs, reward, done, info = env.step(action, timeout=max_exec_time)
                # env.runtime.commit_after_step(step_count)
            except Exception as e:
                obs = str(e)
                self.logger.error(f"Error during environment step: {obs}")

            env_exec_time = info["total_time"]
            total_step_time = llm_exec_time + env_exec_time
            total_time_traj += total_step_time
            step_count += 1  # Increment the step count

            if self.use_fn_calling:
                assistant_response = response.choices[0].message.dict()
                if isinstance(assistant_response.get("annotations"), list):
                    assistant_response.pop("annotations", None)
                for k, v in list(assistant_response.items()):
                    if k != "tool_calls" and isinstance(v, list):
                        assistant_response.pop(k, None)
                if assistant_response.get("tool_calls", None):
                    assistant_response["tool_calls"] = assistant_response["tool_calls"][
                        :1
                    ]  # only keep the first tool call
                self.history.append(assistant_response)
                # add tool response / user response to history
                tool_calls = getattr(response.choices[0].message, "tool_calls", None) or []
                if tool_calls:
                    try:
                        function_name = tool_calls[0].function.name
                        function_id = tool_calls[0].id
                        self.history.append(
                            {
                                "role": "tool",
                                "content": self._truncate_observation_for_history(str(obs)),
                                "name": function_name,
                                "tool_call_id": function_id,
                            }
                        )
                        self.logger.warning("logging fn response as a tool call")
                        self.logger.warning(f"number of fn calls: {len(tool_calls)}")
                    except Exception as e:
                        self.logger.error(f"Error logging tool response: {e}")
                        self.logger.warning("fallback: logging fn response as a tool call")
                        self.history.append(
                            {"role": "user", "content": self._truncate_observation_for_history(str(obs))}
                        )
                else:
                    self.logger.warning(
                        "no tool call returned; logging observation as a user message"
                    )
                    self.history.append(
                        {"role": "user", "content": self._truncate_observation_for_history(str(obs))}
                    )
            else:
                self.logger.warning("logging fn response as a user message")
                assistant_message = f"{thought}\n\n{action.to_xml_string()}"
                # assistant_message = f"{thought}\n\n{original_xml_str}"
                self.history.append({"role": "assistant", "content": assistant_message})
                self.history.append(
                    {"role": "user", "content": self._truncate_observation_for_history(str(obs))}
                )

            # Log the thought, action, and observation
            self.logger.info(f"OBSERVATION:\n{obs}\n")
            self.logger.info("-" * 50)

            # Check if the agent has reached limits or done
            # check if agent has finished naturally i.e. the agent uses the finish tool
            if done:
                if steps_remaining > 0:
                    self.logger.info(
                        f"Agent has finished naturally before step limit. current step count: {step_count}. max steps: {max_steps}."
                    )
                    exit_reason = "agent"
                elif steps_remaining == 0:
                    self.logger.info(
                        f"Agent finised on reaching the maximum number of steps: {max_steps}. current step count: {step_count}."
                    )
                    exit_reason = "max_step_limit"
                else:
                    self.logger.info(
                        f"Agent has finished after continuing past the max steps: {max_steps}. current step count: {step_count}."
                    )
                    exit_reason = "agent_max_step_limit"
            # check for token limit
            elif total_tokens >= max_token_limit:
                self.logger.info(
                    f"Agent reached max tokens: {max_token_limit}. Current token count: {total_tokens}. Exiting."
                )
                exit_reason = "token_limit"
                done = True
            # check for absolute step limit | note that the max steps is just indicative but the absolute step limit is the hard limit
            elif step_count >= max_steps_absolute:
                self.logger.info(
                    f"Agent reached max steps: {max_steps_absolute}. Exiting."
                )
                exit_reason = "abs_step_limit"
                done = True

            elif total_time_traj >= max_total_time:
                self.logger.info(f"Agent reached max time: {max_total_time}. Exiting.")
                exit_reason = "timeout"
                done = True

            # Create a TrajectoryStep object and append to the list
            trajectory_step = TrajectoryStep(
                # key parts
                step_idx=step_count - 1,
                thought=thought,
                action=action.to_xml_string(),
                observation=str(obs),
                done=done,
                info=info,  # also store the info to be safe
                # tokens
                token_usage_prompt=prompt_tokens,
                token_usage_completion=completion_tokens,
                token_usage_total=total_tokens,
                # metadata (current step stats)
                llm_exec_time=llm_exec_time,
                env_exec_time=env_exec_time,
                total_step_time=total_step_time,
                total_time_traj=total_time_traj,
                step_count=step_count,
            )
            self.trajectory_steps.append(trajectory_step)

        # get the output patch
        # output_patch, _ = env.runtime.run(f"git diff {initial_commit} HEAD")
        # output_patch, _ = env.runtime.run(f"git diff {initial_commit} HEAD -- . ':(exclude)pyproject.toml'")
        # env.runtime.soft_git_reset()

        # compute output patch cummulatively from the start using git diff from the initial commit
        output_patch = env.runtime.get_patch()

        # Create a Trajectory object
        self.trajectory = Trajectory(
            trajectory_steps=[
                traj_step.model_dump() for traj_step in self.trajectory_steps
            ],
            problem_statement=problem_statement,
            docker_image=env.runtime.docker_image,
            agent_args=asdict(self.args),
            env_args=asdict(env.args),
            max_steps=max_steps,
            max_steps_absolute=max_steps_absolute,
            max_token_limit=max_token_limit,
            max_llm_time=max_llm_time,
            max_exec_time=max_exec_time,
            max_total_time=max_total_time,
            exit_reason=exit_reason,  # reason for exiting. must be one of the [agent, max_step_limit, agent_max_step_limit, abs_step_limit, token_limit, timeout, llm_query_error]
            output_patch=output_patch,
        )

        self.logger.info(f"Agent completed in {time.time() - start_time} seconds.")
        return self.trajectory
