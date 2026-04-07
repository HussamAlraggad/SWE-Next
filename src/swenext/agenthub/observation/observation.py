import re
from typing import Dict
from swenext.agenthub.action import Action
from swenext.agenthub import CONTINUE_MSG


class Observation:
    def __init__(self, bash_output, error_code, action: Action, num_lines: int=40):
        self.bash_output = bash_output
        self.error_code = error_code
        self.action = action
        self.num_lines = num_lines

    def _truncate_lines(self, text: str) -> str:
        lines = text.splitlines() if text else []
        if len(lines) > 2 * self.num_lines:
            top_lines = "\n".join(lines[: self.num_lines])
            bottom_lines = "\n".join(lines[-self.num_lines :])
            divider = "-" * 50
            return (
                f"{top_lines}\n"
                f"{divider}\n"
                f"<Observation truncated in middle for saving context>\n"
                f"{divider}\n"
                f"{bottom_lines}"
            )
        return text

    def __str__(self):
        # empty or no function call
        if not self.action.function_name:
            return CONTINUE_MSG
        elif self.action.function_name == "finish" or self.action.function_name == "submit":
            return "<<< Finished >>>"
        else:
            truncated_output = self._truncate_lines(self.bash_output)
            if self.action.function_name == "execute_bash" or self.action.function_name == "bash":
                output = (
                    f"Exit code: {self.error_code}\n"
                    f"Execution output of [{self.action.function_name}]:\n"
                    f"{truncated_output}"
                )
            else:
                output = f"Execution output of [{self.action.function_name}]:\n{truncated_output}"
            return output
