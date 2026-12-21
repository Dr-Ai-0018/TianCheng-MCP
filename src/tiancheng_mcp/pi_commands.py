"""Per-command audit events for Pi's own shell tools.

Pi reports each tool call as ``tool_execution_start`` {toolCallId, toolName,
args} and ``tool_execution_end`` {toolCallId, result, isError}. Its shell tools
are ``bash`` and ``powershell``; a finished command's exit code is in
``result.structuredContent.exit_code``. Each shell call becomes a
``command_started`` event with the redacted, bounded command text and a
``command_completed`` event with status and exit code. Output is never kept.
"""

from __future__ import annotations

import re
from typing import Any

from .agent_adapters import redact_text

SHELL_TOOLS = frozenset({"bash", "powershell"})
MAX_COMMAND_BYTES = 4096
MAX_PENDING = 1024
# Nested calls use "<parent>/<n>" ids.
ITEM_ID = re.compile(r"[A-Za-z0-9_./:-]{1,128}\Z")

MAX_RAW_ID = 512

ShellEvent = tuple[str, str, dict[str, Any], bool]


def _public_id(item: object) -> str | None:
    return item if isinstance(item, str) and ITEM_ID.fullmatch(item) else None


def _exit_code(result: object) -> int | None:
    structured = result.get("structuredContent") if isinstance(result, dict) else None
    code = structured.get("exit_code") if isinstance(structured, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


class PiShellTracker:
    """Match Pi shell tool starts with their ends inside one run."""

    def __init__(self) -> None:
        self.pending: dict[str, str] = {}

    def observe(self, raw: dict) -> ShellEvent | None:
        kind = raw.get("type")
        if kind == "tool_execution_start" and raw.get("toolName") in SHELL_TOOLS:
            return self._started(raw)
        if kind == "tool_execution_end" and raw.get("toolCallId") in self.pending:
            return self._completed(raw)
        return None

    def _started(self, raw: dict) -> ShellEvent:
        tool = raw["toolName"]
        item = raw.get("toolCallId")
        # Pairing uses the raw id (providers' ids may contain "|" etc.);
        # only a plain id is shown in event data.
        if isinstance(item, str) and 0 < len(item) <= MAX_RAW_ID and len(self.pending) < MAX_PENDING:
            self.pending[item] = tool
        item_id = _public_id(item)
        args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
        command = args.get("command")
        text, clipped = redact_text(command if isinstance(command, str) else "", MAX_COMMAND_BYTES)
        data = {"tool": tool, "command": text, "item_id": item_id}
        return "command_started", f"{tool}: {text}", data, clipped

    def _completed(self, raw: dict) -> ShellEvent:
        tool = self.pending.pop(raw["toolCallId"])
        item_id = _public_id(raw["toolCallId"])
        code = _exit_code(raw.get("result"))
        if raw.get("isError") is True:
            # No exit code: timed out, aborted, or refused before running.
            status = "failed"
        else:
            status, code = "completed", 0 if code is None else code
        data = {"tool": tool, "status": status, "exit_code": code, "item_id": item_id}
        return "command_completed", f"Command completed ({tool}): status={status}, exit_code={code}", data, False
