"""Provider-owned run options: the shared run code asks, never names one.

A provider that accepts per-session defaults and per-run overrides (model,
extra write roots, run actions such as fork or review, a manual approval
channel) declares them in a subclass. The base class accepts none, which is
also what an unknown provider gets. Path-valued options are only declared
here; the service resolves every one through its own access policy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONTINUE = "continue"


@dataclass(frozen=True)
class PathOption:
    """How the service authorizes one path-valued option."""

    operation: str  # access-policy operation: "read" or "write"
    must_exist: bool
    expect: str  # "file" or "directory"
    many: bool = False  # a list of paths, always present (possibly empty) once prepared


class AgentOptions:
    # TypedDict describing the options in the MCP schema; None accepts none.
    input_type: Any = None
    actions: frozenset[str] = frozenset({CONTINUE})
    path_options: Mapping[str, PathOption] = {}

    def normalize(self, value: Mapping[str, Any] | None, *, allow_null: bool = False) -> dict[str, Any]:
        """Validate options; with ``allow_null`` a null removes a session default."""
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("agent options must be an object")
        if any(item is not None or not allow_null for item in value.values()):
            raise NotImplementedError("This agent provider accepts no run options")
        return {}

    def merge(self, defaults: Mapping[str, Any] | None,
              overrides: Mapping[str, Any] | None) -> dict[str, Any]:
        merged = self.normalize(defaults)
        for key, value in self.normalize(overrides, allow_null=True).items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        return merged

    def summarize(self, value: Mapping[str, Any] | None) -> dict[str, Any]:
        """A bounded, non-secret summary suitable for MCP payloads."""
        self.normalize(value)
        return {}

    def environment(self, prepared: Mapping[str, Any]) -> dict[str, str] | None:
        """Fixed child environment additions derived from prepared options."""
        return None

    def launch_context(self, prepared: Mapping[str, Any]) -> dict[str, Any]:
        """Requested-policy fields recorded with the launch (never secrets)."""
        return {
            "requested_approval_policy": None,
            "requested_auto_review": False,
            "requested_additional_write_roots": [],
        }

    def manual_approval(self, prepared: Mapping[str, Any]) -> bool:
        return False

    def manual_launch(self, prefix: list[str], *, prompt: str, cwd: str, sandbox: str,
                      profile: Any, options: Mapping[str, Any], native_id: str | None,
                      runtime_home: Path | None, environment: Mapping[str, str],
                      action: str) -> tuple[Any, list[str]]:
        """Parser and argv for a run whose approvals go back to the caller."""
        raise ValueError("Manual approval is not supported by this agent provider")


def check_action(action: str, own: AgentOptions, all_actions: frozenset[str]) -> None:
    if action not in all_actions:
        raise ValueError("Agent run action must be one of: " + ", ".join(sorted(all_actions)))
    if action not in own.actions:
        raise NotImplementedError(
            "This agent provider supports run actions: " + ", ".join(sorted(own.actions)))
