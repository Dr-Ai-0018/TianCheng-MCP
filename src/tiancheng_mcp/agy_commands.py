"""Per-command audit events for agy's own ``run_command`` tool.

In workspace-write mode agy reports each command as ``step_update`` rows with
``step_type: "tool"``, ``tool_name: "run_command"``, a ``step_index``, and
``tool_info.parameters.CommandLine``; ``state`` goes ACTIVE, then DONE or
ERROR. A DONE row's ``tool_info.output`` starts with ``Duration: Ns`` and
``Command exited with code N.``. agy repeats rows for one step, so each step
yields at most one ``command_started`` and one ``command_completed``. The
command text is redacted and bounded; output is never kept.
"""

from __future__ import annotations

import re
from typing import Any

from .agent_adapters import redact_text

COMMAND_TOOL = "run_command"
MAX_COMMAND_BYTES = 4096
MAX_STEPS = 1024
_EXIT = re.compile(r"Command exited with code (-?\d{1,10})\.")

ShellEvent = tuple[str, str, dict[str, Any], bool]


def _command(body: dict) -> tuple[str, bool]:
    info = body.get("tool_info") if isinstance(body.get("tool_info"), dict) else {}
    parameters = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
    text = parameters.get("CommandLine")
    return redact_text(text if isinstance(text, str) else "", MAX_COMMAND_BYTES)


def _exit_code(body: dict) -> int | None:
    info = body.get("tool_info") if isinstance(body.get("tool_info"), dict) else {}
    output = info.get("output")
    found = _EXIT.search(output[:256]) if isinstance(output, str) else None
    return int(found.group(1)) if found else None


class AgyCommandTracker:
    """Turn one run's ``run_command`` steps into started/completed events."""

    def __init__(self) -> None:
        self.started: set[int] = set()
        self.completed: set[int] = set()

    def observe(self, body: dict) -> ShellEvent | None:
        if body.get("step_type") != "tool" or body.get("tool_name") != COMMAND_TOOL:
            return None
        step, state = body.get("step_index"), body.get("state")
        if type(step) is not int or len(self.started) + len(self.completed) >= 2 * MAX_STEPS:
            return None
        item_id = f"step-{step}"
        if state == "ACTIVE" and step not in self.started and step not in self.completed:
            self.started.add(step)
            text, clipped = _command(body)
            data = {"tool": COMMAND_TOOL, "command": text, "item_id": item_id}
            return "command_started", f"{COMMAND_TOOL}: {text}", data, clipped
        if state in {"DONE", "ERROR"} and step not in self.completed:
            self.completed.add(step)
            code = _exit_code(body) if state == "DONE" else None
            # DONE without a readable exit line still ran; ERROR never reported an exit.
            status = "completed" if state == "DONE" else "failed"
            data = {"tool": COMMAND_TOOL, "status": status, "exit_code": code, "item_id": item_id}
            return ("command_completed",
                    f"Command completed ({COMMAND_TOOL}): status={status}, exit_code={code}", data, False)
        return None

    def denied(self, body: dict) -> ShellEvent | None:
        """agy's permission layer refused the step: close it as denied if it was announced."""
        step = body.get("step_index")
        if body.get("tool_name") != COMMAND_TOOL or type(step) is not int or step in self.completed:
            return None
        self.completed.add(step)
        if step not in self.started:
            return None
        # Same vocabulary as the other trackers: it never ran, so it failed without an exit code.
        data = {"tool": COMMAND_TOOL, "status": "failed", "exit_code": None, "item_id": f"step-{step}",
                "reason": "denied"}
        return "command_completed", f"Command completed ({COMMAND_TOOL}): status=failed (denied)", data, False
