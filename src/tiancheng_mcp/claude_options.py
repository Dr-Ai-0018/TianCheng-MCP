"""Claude Code run options: model, reasoning effort, and the manual approval channel.

``manual_approval: true`` (workspace-write only) hands Claude's own permission
prompts to the caller instead of Claude's auto mode: Claude runs in its
``default`` permission mode with ``--permission-prompt-tool stdio`` and
stream-json input, asks over stdio before each edit or command its rules do
not already allow, and the caller answers through ``agent_approval`` (see
``claude_approvals``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .model_effort_options import ModelEffortInput, ModelEffortOptions

MANUAL = "manual_approval"


class ClaudeInput(ModelEffortInput, total=False):
    """Model, effort, and ``manual_approval`` (Claude asks the caller before edits and commands)."""

    manual_approval: bool | None


class ClaudeOptions(ModelEffortOptions):
    input_type = ClaudeInput

    def __init__(self, levels: tuple[str, ...], model: re.Pattern[str], actions: frozenset[str]) -> None:
        super().__init__("Claude Code", levels, model, actions)

    def normalize(self, value: Mapping[str, Any] | None, *, allow_null: bool = False) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("agent options must be an object")
        normalized = super().normalize({k: v for k, v in value.items() if k != MANUAL}, allow_null=allow_null)
        if MANUAL in value:
            flag = value[MANUAL]
            if flag is None and not allow_null:
                raise ValueError(f"{self.label} option {MANUAL} cannot be null")
            if flag is not None and type(flag) is not bool:
                raise ValueError(f"{self.label} option {MANUAL} must be true or false")
            normalized[MANUAL] = flag
        return normalized

    def summarize(self, value: Mapping[str, Any] | None) -> dict[str, Any]:
        options = self.normalize(value)
        summary = super().summarize({k: v for k, v in options.items() if k != MANUAL})
        if MANUAL in options:
            summary[MANUAL] = options[MANUAL]
        return summary

    def arguments(self, options: Mapping[str, Any] | None, *, default_model: str | None = None) -> list[str]:
        rest = {k: v for k, v in self.normalize(options).items() if k != MANUAL}
        return super().arguments(rest, default_model=default_model)

    def manual_approval(self, prepared: Mapping[str, Any]) -> bool:
        return bool(prepared.get(MANUAL))

    def manual_launch(self, prefix: list[str], *, prompt: str, cwd: str, sandbox: str,
                      profile: Any, options: Mapping[str, Any], native_id: str | None,
                      runtime_home: Path | None, environment: Mapping[str, str],
                      action: str) -> tuple[Any, list[str]]:
        from .claude_adapter import ClaudeCodeAdapter
        from .claude_approvals import ClaudeApprovalParser

        if sandbox != "workspace-write":
            raise ValueError("Claude manual approval requires a workspace-write session")
        parser = ClaudeApprovalParser(prompt)
        command = ClaudeCodeAdapter().build_command(
            profile, prefix, prompt=prompt, cwd=cwd, sandbox=sandbox, native_session_id=native_id,
            invocation_options=options, action=action, manual_approval=True)
        return parser, command
