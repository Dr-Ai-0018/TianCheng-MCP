"""Claude Code profile settings: the host-owned command capability."""

from __future__ import annotations

from typing import Any, Mapping

from .agent_profile_rules import Field, Output, ProfileRules

COMMAND_MODES = frozenset({"off", "trusted-shell"})


class ClaudeProfileRules(ProfileRules):
    host_shell_label = "Claude trusted-shell"
    host_shell_revoked = "Claude command permission revoked"
    session_option_keys = ("claude_command_mode",)

    def file_fields(self, version: int) -> Mapping[str, object]:
        return {"claude_command_mode": "off"} if version >= 2 else {}

    def option_defaults(self) -> Mapping[str, Any]:
        return {"claude_command_mode": "off"}

    def signature_defaults(self) -> Mapping[str, Any]:
        return {"claude_command_mode": "off"}

    def parse(self, raw: Mapping[str, Any], name: str, version: int) -> dict[str, Any]:
        mode = raw.get("claude_command_mode", "off")
        if not isinstance(mode, str) or mode not in COMMAND_MODES:
            raise ValueError(f"Invalid claude_command_mode for agent profile {name}")
        return {"claude_command_mode": mode}

    def check_profile(self, profile: Any) -> None:
        mode = profile.claude_command_mode
        if not isinstance(mode, str) or mode not in COMMAND_MODES:
            raise ValueError("claude_command_mode must be off or trusted-shell")

    def summary(self, profile: Any) -> dict[str, Any]:
        return {"claude_command_mode": profile.claude_command_mode}

    # workspace-write lets Claude's auto mode run commands as the host user.
    writable_host_shell = True

    def host_shell(self, session_options: Mapping[str, Any], sandbox: str = "read-only") -> bool:
        return (session_options.get("claude_command_mode") == "trusted-shell"
                or super().host_shell(session_options, sandbox))

    def session_summary(self, session_options: Mapping[str, Any], sandbox: str = "read-only") -> dict[str, Any]:
        return {
            "claude_command_mode": session_options.get("claude_command_mode", "off"),
            "claude_command_scope": "host-user" if self.host_shell(session_options, sandbox) else "none",
        }

    def row(self, definition: Mapping[str, Any]) -> dict[str, Any]:
        mode = definition.get("claude_command_mode", "off")
        return {} if mode == "off" else {"claude_command_mode": mode}

    def form(self, profile: dict[str, Any], field: Field, output: Output) -> None:
        super().form(profile, field, output)
        output("trusted-shell 允许宿主命令；只有明确需要时才选择。")
        profile["claude_command_mode"] = field(
            "Claude 命令档位 off / trusted-shell", profile.get("claude_command_mode", "off"))


RULES = ClaudeProfileRules()
