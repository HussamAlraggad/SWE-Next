# editagent_script.py

import openai
import re
import yaml
import os
import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from datetime import datetime
import json
import concurrent.futures
import threading
import docker
import traceback

from swenext.agenthub.runtime.docker import DockerRuntime
from swenext.agenthub.environment.env import EnvArgs, RepoEnv
from swenext.agenthub.agent.agent import AgentArgs, Agent

from swenext.docker_bash_utils.docker_list_tags import fetch_docker_tags
from swenext.agenthub.utils.log import get_logger
from swenext.agenthub.utils.dotenv import maybe_load_dotenv_keys_if_missing
from swenext.logging import setup_logging, INFO
from swenext.agenthub.utils.utils import get_parsed_commit

from fire import Fire
from swenext.agenthub.utils.utils import match_dockerimage_to_repo
from swenext.agenthub import SUPPORTED_REPOS
from datasets import load_dataset
from swenext.agenthub.trajectory import TrajectoryStep, Trajectory
import time

##############################################################################
# Initialize Logger
##############################################################################
logger = get_logger(__name__)  # Initialize the logger

##############################################################################
# Initialize File Lock for Thread-Safe Writing
##############################################################################
file_lock = threading.Lock()


##############################################################################
# Utility Function
##############################################################################
def _iter_jsonl(path: str):
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def _load_local_jsonl(
    path: str,
    *,
    start_idx: int,
    k: int,
    shuffle: bool,
    shuffle_seed: int,
) -> List[Dict]:
    """
    Load JSONL dataset entries from a local file.

    Note: for large files, `shuffle=True` will load the entire file into memory.
    """
    if shuffle:
        data = list(_iter_jsonl(path))
        random.Random(shuffle_seed).shuffle(data)
        if k < 0:
            return data[start_idx:]
        return data[start_idx : start_idx + k]

    out: List[Dict] = []
    for i, entry in enumerate(_iter_jsonl(path)):
        if i < start_idx:
            continue
        out.append(entry)
        if k >= 0 and len(out) >= k:
            break
    return out


def _make_failure_trajectory_json(
    *,
    ds: Dict[str, Any],
    exp_name: str,
    max_steps: int,
    max_steps_absolute: int,
    step_timeout: int,
    max_reward_calc_time: int,
    max_tokens: int,
    max_total_time: int,
    llm_name: str,
    use_fn_calling: bool,
    scaffold: str,
    error_message: str,
    exit_reason: str = "pipeline_error",
) -> str:
    """
    Best-effort trajectory serialization for cases where `runagent` crashes.

    Important: `runagent_multiple` must write *one JSONL line per selected ds row*
    so pooled evaluators can safely merge shard outputs.
    """
    docker_image = ""
    problem_statement = ""
    try:
        docker_image = str(ds.get("docker_image") or "")
    except Exception:
        docker_image = ""
    try:
        problem_statement = str(ds.get("problem_statement") or "")
    except Exception:
        problem_statement = ""

    step = TrajectoryStep(
        step_idx=0,
        thought="",
        action="",
        observation=error_message,
        done=True,
        info={
            "pipeline_error": True,
            "exit_reason": exit_reason,
        },
        token_usage_prompt=0,
        token_usage_completion=0,
        token_usage_total=0,
        llm_exec_time=0.0,
        env_exec_time=0.0,
        total_step_time=0.0,
        total_time_traj=0.0,
        step_count=0,
    )

    traj = Trajectory(
        trajectory_steps=[step],
        problem_statement=problem_statement,
        docker_image=docker_image,
        exp_name=exp_name,
        env_args={},
        agent_args={
            "llm_name": llm_name,
            "use_fn_calling": bool(use_fn_calling),
            "scaffold": scaffold,
        },
        ds=ds,
        max_steps=int(max_steps),
        max_steps_absolute=int(max_steps_absolute),
        max_token_limit=int(max_tokens),
        max_llm_time=0,
        max_exec_time=int(step_timeout),
        max_total_time=int(max_total_time),
        exit_reason=exit_reason,
        output_patch="",
        reward=0.0,
        reward_calc_time=0.0,
        test_output=error_message,
        custom_test_outputs={},
        regression_test_output=None,
        verifier_prob=None,
        reproduction_test_scores=[],
    )
    return traj.model_dump_json()


def get_docker_images(repo_name) -> List[str]:
    """
    Fetches the list of Docker images available for the base image.

    Returns:
        A list of Docker image tags.
    """
    base_image = f"namanjain12/{repo_name}new"
    tags = fetch_docker_tags(base_image)
    docker_image_list = [f"{base_image}:{x['name']}" for x in tags]
    return docker_image_list


def prepull_docker_image(docker_image: str) -> bool:
    """
    Prepulls a single Docker image.
    
    Args:
        docker_image: The Docker image name to pull
        
    Returns:
        True if successful, False otherwise
    """
    try:
        pull_image = docker_image
        if docker_image.startswith("local/"):
            # Historical trajectories often store `local/<repo>_final:<sha>` while the
            # actual Docker Hub images live under a mirror namespace. Mirror the same
            # rewrite logic used by `DockerRuntime` so prepull works as expected.
            pull_image = DockerRuntime._rewrite_local_final_to_mirror(docker_image)
            if pull_image == docker_image:
                logger.warning(
                    f"Skipping invalid docker pull for local image ref: {docker_image}"
                )
                return False
            logger.info(
                f"Rewriting docker_image for pull: {docker_image} -> {pull_image}"
            )
        client = docker.from_env()
        logger.info(f"Pulling Docker image: {pull_image}")
        client.images.pull(pull_image)
        logger.info(f"Successfully pulled Docker image: {pull_image}")
        return True
    except Exception as e:
        logger.error(f"Failed to pull Docker image {docker_image}: {e}")
        return False


def prepull_docker_images(ds_selected: List[Dict], max_workers: Optional[int] = None) -> None:
    """
    Prepulls all Docker images in parallel before starting the main execution.
    
    Args:
        ds_selected: List of dataset entries containing docker_image keys
        max_workers: Maximum number of threads for parallel pulling
    """
    # Extract unique Docker images
    docker_images = list(set([ds_entry["docker_image"] for ds_entry in ds_selected]))
    logger.info(f"Starting parallel prepull of {len(docker_images)} unique Docker images...")
    
    # Use ThreadPoolExecutor for I/O bound operations like Docker pulls
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit all pull tasks
        future_to_image = {
            executor.submit(prepull_docker_image, docker_image): docker_image
            for docker_image in docker_images
        }
        
        # Track results
        successful_pulls = []
        failed_pulls = []
        
        for future in concurrent.futures.as_completed(future_to_image):
            docker_image = future_to_image[future]
            try:
                success = future.result()
                if success:
                    successful_pulls.append(docker_image)
                else:
                    failed_pulls.append(docker_image)
            except Exception as e:
                logger.error(f"Exception during prepull of {docker_image}: {e}")
                failed_pulls.append(docker_image)
    
    logger.info(f"Prepull completed. Success: {len(successful_pulls)}, Failed: {len(failed_pulls)}")
    if failed_pulls:
        logger.warning(f"Failed to pull images: {failed_pulls}")


##############################################################################
# editagent Functions
##############################################################################
def run_agent_with_restarts(
    agent,
    env,
    max_steps=40,
    num_restarts=1,
    temperature=0.0,
    max_steps_absolute=50,
    step_timeout: int = 90,
    use_fn_calling: bool = True,
    max_reward_calc_time: int = 300,
    max_iterations: int = 1,
    scaffold: str = "r2egym",
    max_tokens: int = 65536,
    max_total_time: int = 5400,
):
    """
    Iterative eval protocol:
    - normally run the agent
    - run for maximum num_iterations = 3 times
    - stop if trajectory.exit_reason == "agent"
    - otherwise continue iteratively till maximum iterations
    - finally choose the trajectory with the lowest number of steps
    - note restarts and iterative_evals are different (so just use one of them | add an assert flag)
    - also if original is at temp = 0, then we do next with 0.1 and 0.2 and so on (max 0.2)
    """
    steps_per_agent = max_steps // num_restarts
    logger.warning(f"running {steps_per_agent} steps per agent")

    # only one of restarts > 1 and iterative_eval can be True
    iterative_eval = max_iterations > 1
    assert not (num_restarts > 1 and iterative_eval), "only one of restarts > 1 and iterative_eval can be True"
    logger.warning(f"Using iterations: {max_iterations}, using iterative protocol: {iterative_eval}")

    # if original is at temp = 0, then we do next with 0.1 and 0.2 and so on (max 0.2)
    # if temperature is 0, create list of increasing temperatures up to 0.2
    if temperature == 0:
        temperatures = [0.0 + 0.1 * i for i in range(max_iterations)]
        temperatures = [min(t, 0.2) for t in temperatures]  # cap at 0.2
    else:
        temperatures = [temperature] * max_iterations
    logger.warning(f"Using temperatures: {temperatures}")

    # run the agent in iterative protocol
    trajectories = []
    for iteration in range(max_iterations):
        for idx in range(num_restarts):
            logger.warning(f"running agent at idx: {idx+1}")
            trajectory = agent.run(
                env,
                max_steps=steps_per_agent,
                temperature=temperatures[iteration],
                max_steps_absolute=max_steps_absolute,
                max_exec_time=step_timeout,
                use_fn_calling=use_fn_calling,
                scaffold=scaffold,
                max_token_limit=max_tokens,
                max_total_time=max_total_time,
            )
        if trajectory.exit_reason == "agent":
            logger.warning(f"agent self-finished at iteration: {iteration}")
            return trajectory
        trajectories.append(trajectory)

    # choose the trajectory with the lowest number of steps
    trajectory = min(trajectories, key=lambda x: x.num_steps)
    return trajectory

def runagent(
    ds,
    exp_name: Optional[str] = None,
    max_steps=40,
    num_restarts=1,
    max_steps_absolute=50,
    llm_name="gpt-5-mini",
    temperature=0,
    use_fn_calling: bool = True,
    backend: str = "kubernetes", # "kubernetes" or "docker"
    step_timeout: int = 90,
    max_reward_calc_time: int = 300,
    max_iterations: int = 1,
    scaffold: str = "r2egym",
    max_tokens: int = 65536,
    max_total_time: int = 5400,
    docker_image_override: Optional[str] = None,
    repo_path_override: Optional[str] = None,
    docker_kwargs_override: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Runs the editagent agent on a specified Docker image.

    Args:
        docker_image: The Docker image to use for the environment.
        traj_dir: Directory to save trajectories.
        jsonl_file: Path to the JSONL file to save results. If not provided, generated using traj_dir and exp_name.
        exp_name: Experiment name. Used if jsonl_file is not provided. If not provided, a unique name is generated.
    """
    logger = setup_logging(
        name=ds["docker_image"].replace("/", "_"),
        log_file=f"run_logs/{exp_name}/{ds['docker_image'].replace('/', '_')}.log",
        console=True,
        level=INFO,
    )
    logger.info(f"Starting editagent on Docker image: {ds['docker_image']}")
    logger.info(f"Using LLM: {llm_name}")
    logger.info(f"Max Steps: {max_steps}")

    effective_use_fn_calling = use_fn_calling
    if "minimax" in (llm_name or "").lower():
        if use_fn_calling:
            logger.warning("MiniMax detected; forcing use_fn_calling=False for stability.")
        effective_use_fn_calling = False

    maybe_load_dotenv_keys_if_missing(
        [
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_BASE",
            "OPENAI_BASE_URL",
            "LLM_BASE_URL",
        ]
    )

    assert scaffold in ["r2egym", "sweagent", "openhands"], f"Scaffold is {scaffold}, must be one of [r2egym, sweagent, openhands]"
    # Generate a unique experiment name if not provided
    if exp_name is None:
        exp_name = datetime.now().strftime("%Y%m%d_%H%M%S")

    # Initialize environment arguments
    env_args = EnvArgs(
        ds=ds,
        repo_path=repo_path_override if repo_path_override is not None else ds.get("repo_path"),
        docker_image=(
            docker_image_override
            if docker_image_override is not None
            else ds.get("docker_image_override")
        ),
        docker_kwargs=(
            docker_kwargs_override
            if docker_kwargs_override is not None
            else (ds.get("docker_kwargs") or {})
        ),
    )

    # Initialize the RepoEnv
    env = RepoEnv(env_args, logger=logger, backend=backend, step_timeout=step_timeout)
    # set agent args
    if effective_use_fn_calling:
        assert scaffold != "sweagent", "SWEagent scaffold does not support fn calling"
        agent_args = AgentArgs.from_yaml(
            Path(f"./src/swenext/agenthub/config/{scaffold}/edit_fn_calling.yaml")
        )
    else:
        agent_args = AgentArgs.from_yaml(
            Path(f"./src/swenext/agenthub/config/{scaffold}/edit_non_fn_calling.yaml")
        )
    agent_args.llm_name = llm_name

    # Initialize the agent
    agent = Agent(name="EditAgent", args=agent_args, logger=logger)

    # run agent editagent
    overall_start_time = time.time()
    try:
        trajectory = run_agent_with_restarts(
            agent,
            env,
            max_steps=max_steps,
            num_restarts=num_restarts,
            temperature=temperature,
            max_steps_absolute=max_steps_absolute,
            step_timeout=step_timeout,
            use_fn_calling=effective_use_fn_calling,
            max_reward_calc_time=max_reward_calc_time,
            max_iterations=max_iterations,
            scaffold=scaffold,
            max_tokens=max_tokens,
            max_total_time=max_total_time,
        )
    except Exception as e:
        logger.error(
            f"Error during agent run for Docker image {ds['docker_image']}: {e}"
        )
        return None

    # also get the gt outputs
    reward_calc_started = time.time()
    remaining_time = max_total_time - (time.time() - overall_start_time)
    if remaining_time <= 0:
        logger.warning(
            f"Sample exceeded max_total_time={max_total_time}s before reward calculation; skipping tests."
        )
        reward, test_output = 0.0, f"TIMEOUT: exceeded max_total_time={max_total_time}s"
        trajectory.exit_reason = "timeout"
        reward_calc_time = 0.0
    else:
        reward_timeout = int(min(max_reward_calc_time, max(1.0, remaining_time)))
        reward, test_output = env.runtime._calculate_reward(
            get_test_output=True, timeout=reward_timeout
        )
        reward_calc_time = time.time() - reward_calc_started
        if reward_timeout < max_reward_calc_time and not (reward is True or reward == 1 or reward == 1.0):
            trajectory.exit_reason = "timeout"
    # Close the environment and runtime
    env.close()

    # update the trajectory object
    trajectory.reward = reward
    trajectory.test_output = test_output
    trajectory.ds = ds
    trajectory.exp_name = exp_name
    trajectory.reward_calc_time = reward_calc_time # time taken to calculate reward
    logger.warning(f"time taken to calculate reward in seconds: {reward_calc_time:.2f}")

    logger.info(f"editagent completed for Docker image: {ds['docker_image']}")
    # close env and docker runtime
    logger.info(f"Closing environment for Docker image: {ds['docker_image']}")
    return trajectory.model_dump_json()


def runagent_multiple(
    dataset: str,
    split: str,
    k: int = 1,
    traj_dir: str = "./traj",
    exp_name: Optional[str] = None,
    start_idx=0,
    max_steps=40,
    num_restarts=1,
    max_steps_absolute=50,
    max_workers: Optional[int] = None,
    llm_name="gpt-5-mini",
    use_existing: bool = True,
    skip_existing: bool = False,
    temperature: float = 0,
    use_fn_calling: bool = True,
    backend: str = "kubernetes", # "kubernetes" or "docker"
    step_timeout: int = 90,
    max_reward_calc_time: int = 300,
    max_iterations: int = 1,
    scaffold: str = "r2egym",
    prepull_images: bool = False,
    max_tokens: int = 65536,
    shuffle: bool = True,
    shuffle_seed: int = 42,
    delete_docker_image: bool = False,
    delete_docker_image_timeout_s: int = 20,
    max_total_time: int = 5400,
):
    """
    Runs the editagent agent on the first k Docker images.

    Args:
        k: The number of Docker images to process.
        traj_dir: Directory to save trajectories.
        exp_name: Experiment name for the JSONL file. If not provided, a unique name is generated.
        start_idx: The starting index in the Docker images list.
        max_steps: Maximum steps for the agent run.
        max_workers: Maximum number of threads to use.
        prepull_images: Whether to prepull Docker images in parallel before starting execution.
    """
    # Best-effort: hydrate API keys / base URLs from a project `.env` before
    # starting child processes. Avoids `llm_query_error` when users keep keys in
    # `.env` but do not export them in the shell environment.
    maybe_load_dotenv_keys_if_missing(
        [
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_BASE",
            "OPENAI_BASE_URL",
            "LLM_BASE_URL",
        ]
    )

    # Load the dataset (HF dataset name OR local JSONL path)
    if os.path.exists(dataset) and dataset.lower().endswith((".jsonl", ".json")):
        if shuffle:
            logger.warning(
                f"Loading local dataset with shuffle=True will read the entire file into memory: {dataset}"
            )
        ds_selected = _load_local_jsonl(
            dataset,
            start_idx=start_idx,
            k=k,
            shuffle=shuffle,
            shuffle_seed=shuffle_seed,
        )
        logger.info(
            f"Local dataset: {dataset}, selected={len(ds_selected)}, start_idx={start_idx}, k={k}, shuffle={shuffle}"
        )
    else:
        ds = load_dataset(dataset, split=split)
        logger.info(f"{len(ds)}, {k}, {start_idx}")
        if shuffle:
            ds = ds.shuffle(seed=shuffle_seed)
        if k < 0:
            selected_idx = range(start_idx, len(ds))
        else:
            selected_idx = range(start_idx, min(len(ds), start_idx + k))
        ds_selected = [ds[i] for i in selected_idx]

    # print ds_selected stats
    logger.info(
        f"Dataset: {dataset}, Split: {split}, Start Index: {start_idx}, k: {k}"
    )
    logger.info(f"Starting editagent on {len(ds_selected)} Docker images.")

    # Generate a unique experiment name if not provided
    if exp_name is None:
        exp_name = datetime.now().strftime("%Y%m%d_%H%M%S")

    # Ensure traj_dir exists
    traj_dir_path = Path(traj_dir)
    traj_dir_path.mkdir(parents=True, exist_ok=True)

    # Generate a filename for the JSONL file
    jsonl_file = traj_dir_path / f"{exp_name}.jsonl"

    if use_existing:
        # Resume support: when multiple workers are writing separate JSONL files in the same
        # traj_dir (e.g., pooled evaluation), filter against *all* existing trajectories
        # in that directory, not just the current exp_name file.
        existing_dockers: set[str] = set()
        for old_jsonl in traj_dir_path.glob("*.jsonl"):
            try:
                with open(old_jsonl) as f:
                    for line in f:
                        try:
                            existing_dockers.add(
                                Trajectory.load_from_model_dump_json(line).ds[
                                    "docker_image"
                                ]
                            )
                        except Exception:
                            continue
            except FileNotFoundError:
                continue

        if existing_dockers:
            ds_selected = [
                ds_entry
                for ds_entry in ds_selected
                if ds_entry.get("docker_image") not in existing_dockers
            ]

    if skip_existing:
        old_jsonl_files_glob = f"{exp_name[:-1]}*"
        for old_jsonl_file in traj_dir_path.glob(old_jsonl_files_glob):
            with open(old_jsonl_file) as f:
                existing_dockers = [
                    loadline["ds"]["docker_image"]
                    for line in f
                    for loadline in [json.loads(line)]
                    if loadline["reward"] == 1
                ]

            ds_selected = [
                ds_entry
                for ds_entry in ds_selected
                if ds_entry["docker_image"] not in existing_dockers
            ]

    logger.info(
        f"Starting editagent on {len(ds_selected)} Docker images after filtering."
    )

    # Prepull all Docker images in parallel before starting main execution
    if ds_selected and prepull_images:
        logger.info("Prepulling Docker images before starting main execution...")
        prepull_docker_images(ds_selected, max_workers=max_workers)
        logger.info("Docker image prepull completed.")

    # with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
    with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as executor:
        # Submit all tasks to the executor using keyword arguments.
        #
        # IMPORTANT: Always write one JSONL row per selected sample. If a worker
        # crashes (e.g., LLM disconnect, docker API error), we still emit a
        # well-formed Trajectory row so pooled evaluation can merge shards
        # without ending up with "incomplete merged trajectories" (e.g. 299/300).
        future_to_ds: dict[concurrent.futures.Future, dict[str, Any]] = {}
        for ds_entry in ds_selected:
            fut = executor.submit(
                runagent,
                ds=ds_entry,
                exp_name=exp_name,
                max_steps=max_steps,
                num_restarts=num_restarts,
                max_steps_absolute=max_steps_absolute,
                llm_name=llm_name,
                temperature=temperature,
                use_fn_calling=use_fn_calling,
                backend=backend,
                step_timeout=step_timeout,
                max_reward_calc_time=max_reward_calc_time,
                max_iterations=max_iterations,
                scaffold=scaffold,
                max_tokens=max_tokens,
                max_total_time=max_total_time,
            )
            future_to_ds[fut] = ds_entry

        with open(jsonl_file, "a") as f:
            for future in concurrent.futures.as_completed(future_to_ds):
                ds_entry = future_to_ds[future]
                docker_image = ""
                try:
                    docker_image = str(ds_entry.get("docker_image") or "")
                except Exception:
                    docker_image = ""
                try:
                    result = future.result()
                    if not result:
                        result = _make_failure_trajectory_json(
                            ds=ds_entry,
                            exp_name=exp_name,
                            max_steps=max_steps,
                            max_steps_absolute=max_steps_absolute,
                            step_timeout=step_timeout,
                            max_reward_calc_time=max_reward_calc_time,
                            max_tokens=max_tokens,
                            max_total_time=max_total_time,
                            llm_name=llm_name,
                            use_fn_calling=use_fn_calling,
                            scaffold=scaffold,
                            error_message="runagent returned empty result",
                            exit_reason="pipeline_empty_result",
                        )
                    with file_lock:
                        f.write(result + "\n")
                        f.flush()
                except Exception as e:
                    # Use docker_image from above when logging
                    tb = traceback.format_exc()
                    logger.error(f"Exception for Docker image {docker_image}: {e}\n{tb}")
                    result = _make_failure_trajectory_json(
                        ds=ds_entry,
                        exp_name=exp_name,
                        max_steps=max_steps,
                        max_steps_absolute=max_steps_absolute,
                        step_timeout=step_timeout,
                        max_reward_calc_time=max_reward_calc_time,
                        max_tokens=max_tokens,
                        max_total_time=max_total_time,
                        llm_name=llm_name,
                        use_fn_calling=use_fn_calling,
                        scaffold=scaffold,
                        error_message=f"{repr(e)}\n{tb}",
                        exit_reason="pipeline_exception",
                    )
                    with file_lock:
                        f.write(result + "\n")
                        f.flush()

    logger.info(f"editagent completed on {len(ds_selected)} Docker images.")


if __name__ == "__main__":
    # Expose functions via Fire
    Fire(
        {
            "runagent": runagent,
            "runagent_multiple": runagent_multiple,
        }
    )
