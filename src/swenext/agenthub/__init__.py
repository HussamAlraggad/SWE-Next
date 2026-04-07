"""
constants and config for different agents
"""

# supported repos
SUPPORTED_REPOS = [
    "sympy",
    "pandas",
    "pillow",
    "numpy",
    "tornado",
    "coveragepy",
    "aiohttp",
    "pyramid",
    "datalad",
    "scrapy",
    "orange3",
]

# hidden / excluded files: to be hidden from the agent
SKIP_FILES = [
    "run_tests.sh",
    "syn_issue.json",
    "expected_test_output.json",
    "execution_result.json",
    "parsed_commit.json",
    "modified_files.json",
    "modified_entities.json",
    "r2e_tests",
]

SKIP_FILES_NEW = [
    "run_tests.sh",
    "r2e_tests",
]

# # continue msg for agent run loop (in case on null action)
# CONTINUE_MSG = """Please continue working on the task on whatever approach you think is suitable.
# If you think you have solved the task, please first send your answer to user through message and then finish the interaction.
# IMPORTANT: YOU SHOULD NEVER ASK FOR HUMAN HELP.
# IMPORTANT: each response must have both a reasoning and function call. Again each response must have a function call.
# """

CONTINUE_MSG = """
NO TOOL CALL DETECTED.
Reply with EXACTLY ONE tool call.
Allowed: file_editor, execute_bash, search, finish.
Examples (pick ONE):
- file_editor: <function=file_editor><parameter=command>view</parameter><parameter=path>/testbed/reproduce_issue.py</parameter></function>
- execute_bash: <function=execute_bash><parameter=cmd>python /testbed/reproduce_issue.py</parameter></function>
- search: <function=search><parameter=search_term>runtests.py</parameter><parameter=path>/testbed</parameter></function>
- finish: <function=finish><parameter=command>submit</parameter></function>
""".strip()

# timeout for bash commands
CMD_TIMEOUT = 120  # seconds: 5 minutes
