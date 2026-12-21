"""Per-command audit events for Claude Code's shell tools (trusted-shell).

Claude reports each shell call as an assistant ``tool_use`` block and its
outcome as a user ``tool_result`` block with the same id. Windows builds name
the shell tool ``PowerShell``; others ``Bash``. Each call becomes a
``command_started`` event carrying the redacted, bounded command text, and a
``command_completed`` event carrying status and exit code. Output is never kept.
"""

from __future__ import annotations

import re
from typing import Any

from .agent_adapters import redact_text

SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
MAX_COMMAND_BYTES = 4096
MAX_PENDING = 1024
ITEM_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
# Claude prefixes a failed command's result with its exit code.
EXIT_CODE = re.compile(r"\s*(?:Error:\s*)?Exit code (-?\d{1,10})\b")

ShellEvent = tuple[str, str, dict[str, Any], bool]


def _blocks(raw: dict) -> list[dict]:
    message = raw.get("message") if isinstance(raw.get("message"), dict) else {}
    content = message.get("content")
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _outcome(block: dict, detail: object) -> tuple[str, int | None]:
    if isinstance(detail, dict) and detail.get("interrupted") is True:
        return "unknown", None
    if block.get("is_error") is not True:
        # Claude marks every non-zero exit as an error result.
        return "completed", 0
    match = EXIT_CODE.match(_result_text(block))
    # Without an exit code the call was refused or failed before running.
    return "failed", int(match.group(1)) if match else None


class ShellCommandTracker:
    """Match shell tool calls with their results inside one run."""

    def __init__(self) -> None:
        self.pending: dict[str, str] = {}

    def observe(self, source_type: object, raw: dict) -> ShellEvent | None:
        for block in _blocks(raw):
            if (source_type == "assistant" and block.get("type") == "tool_use"
                    and block.get("name") in SHELL_TOOLS):
                return self._started(block)
            if (source_type == "user" and block.get("type") == "tool_result"
                    and block.get("tool_use_id") in self.pending):
                return self._completed(block, raw.get("tool_use_result"))
        return None

    def _started(self, block: dict) -> ShellEvent:
        tool = block["name"]
        item = block.get("id")
        item_id = item if isinstance(item, str) and ITEM_ID.fullmatch(item) else None
        if item_id and len(self.pending) < MAX_PENDING:
            self.pending[item_id] = tool
        payload = block.get("input") if isinstance(block.get("input"), dict) else {}
        command = payload.get("command")
        text, clipped = redact_text(command if isinstance(command, str) else "", MAX_COMMAND_BYTES)
        data = {"tool": tool, "command": text, "item_id": item_id}
        return "command_started", f"{tool}: {text}", data, clipped

    def _completed(self, block: dict, detail: object) -> ShellEvent:
        item_id = block["tool_use_id"]
        tool = self.pending.pop(item_id)
        status, code = _outcome(block, detail)
        data = {"tool": tool, "status": status, "exit_code": code, "item_id": item_id}
        return "command_completed", f"Command completed ({tool}): status={status}, exit_code={code}", data, False
