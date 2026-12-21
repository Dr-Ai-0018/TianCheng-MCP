"""The Claude Code CLI adapter and its stream-json event parser."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

from .agent_options import CONTINUE
from .agent_adapters import (
    synthetic_event,
    AdapterCapabilities,
    AgentEventParser,
    AgentProfile,
    DiscoveryContext,
    HistoryHome,
    MAX_AGENT_PROMPT_CHARS,
    MAX_EVENT_DATA_BYTES,
    NATIVE_SESSION_ID,
    NormalizedEvent,
    native_executable,
    observe_parser_event,
    redact_text,
)
from .claude_commands import ShellCommandTracker
from .claude_profile import RULES as PROFILE_RULES
from .claude_catalog import HISTORY
from .agent_usage import UsageMeter, total
from .claude_options import ClaudeOptions


class ClaudeJsonlParser:
    """Normalize Claude Code stream-json without retaining tool payloads."""

    def __init__(self) -> None:
        self.next_seq = 0
        self.native_session_id: str | None = None
        self.final_message: str | None = None
        self.commands = ShellCommandTracker()
        self.usage = UsageMeter("claude:result.usage")

    def feed_line(self, line: str) -> NormalizedEvent | None:
        if not isinstance(line, str) or not line.strip():
            return None
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict):
            return None
        source_type = raw.get("type")
        # Only init names the conversation: when --resume finds nothing, Claude
        # skips init and its error result carries a throwaway session id.
        candidate = raw.get("session_id")
        if (source_type == "system" and raw.get("subtype") == "init"
                and isinstance(candidate, str) and NATIVE_SESSION_ID.fullmatch(candidate)):
            self.native_session_id = candidate
        normalized_type = "status"
        summary_value: object = source_type or "claude event"
        data: dict[str, Any] = {}
        clipped = False
        shell = self.commands.observe(source_type, raw)
        if shell is not None:
            normalized_type, summary_value, data, clipped = shell
        elif source_type == "system" and raw.get("subtype") == "init":
            normalized_type = "thread_started"
            summary_value = "Claude Code session started"
            if self.native_session_id:
                data = {"session_id": self.native_session_id}
            model = raw.get("model")
            if isinstance(model, str) and _MODEL.fullmatch(model):
                data["model"] = model
            self.usage.note_model(model)
        elif source_type == "assistant":
            message = raw.get("message") if isinstance(raw.get("message"), dict) else {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            text_blocks = [
                block.get("text")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ]
            if not text_blocks:
                return None
            message_text, clipped = redact_text(
                "\n".join(text_blocks), MAX_EVENT_DATA_BYTES
            )
            normalized_type = "agent_message"
            summary_value = message_text
            data = {"text": message_text}
        elif source_type == "result":
            usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
            details = usage.get("output_tokens_details")
            details = details if isinstance(details, dict) else {}
            # Totals for this process; input_tokens excludes cache reads and writes.
            self.usage.record(
                input_tokens=total(usage.get("input_tokens"), usage.get("cache_read_input_tokens"),
                                   usage.get("cache_creation_input_tokens")),
                cache_read_tokens=usage.get("cache_read_input_tokens"),
                cache_write_tokens=usage.get("cache_creation_input_tokens"),
                output_tokens=usage.get("output_tokens"),
                reasoning_tokens=details.get("thinking_tokens"))
            result_text, clipped = redact_text(
                raw.get("result") or raw.get("error") or "Claude Code result",
                MAX_EVENT_DATA_BYTES,
            )
            if raw.get("is_error"):
                normalized_type = "error"
                summary_value = result_text
                data = {"message": result_text}
            else:
                normalized_type = "agent_message"
                summary_value = result_text
                data = {"text": result_text}
                self.final_message = result_text
        elif isinstance(source_type, str):
            data = {"source_type": source_type}
        summary, summary_clipped = redact_text(summary_value)
        event = NormalizedEvent(
            self.next_seq,
            normalized_type,
            summary,
            data,
            clipped or summary_clipped,
        )
        self.next_seq += 1
        observe_parser_event(self, event, raw)
        return event

    def synthetic_event(
        self, event_type: str, summary_value: object, data: dict[str, Any] | None = None
    ) -> NormalizedEvent:
        return synthetic_event(self, event_type, summary_value, data)


FORK = "fork"


# Claude 2.1.321 --effort levels; --model takes an alias (opus) or a full name.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
# fork branches the bound conversation (--fork-session).
# manual_approval hands Claude's own permission prompts to the caller (see claude_approvals).
RUN_OPTIONS = ClaudeOptions(EFFORT_LEVELS, _MODEL, frozenset({CONTINUE, FORK}))


class ClaudeCodeAdapter:
    provider = "claude-code"
    display_name = "Claude Code"
    short_label = "Claude"
    command = "claude"
    default_profile_name = "claude-default"
    history_home = HistoryHome("CLAUDE_CONFIG_DIR", ".claude", "projects")
    history_reader = HISTORY
    exec_builtin = False
    profile_rules = PROFILE_RULES
    run_options = RUN_OPTIONS
    capabilities = AdapterCapabilities(
        attach=True, resume=True, stream=True, cancel=True, fork=True, manual_approval=True
    )

    _SANDBOX_POLICY = {
        "read-only": ("plan", "Read,Glob,Grep"),
        # Claude's own auto mode decides each shell command; tc only records them.
        "workspace-write": ("auto", "Read,Glob,Grep,Edit,Write,Bash,PowerShell"),
    }

    def profiles(self) -> tuple[AgentProfile, ...]:
        return (
            AgentProfile(
                name=self.default_profile_name,
                provider=self.provider,
                command=self.command,
                provider_profile="local-default",
            ),
        )

    def discover_command(self, context: DiscoveryContext) -> list[str] | None:
        return native_executable(self.command)

    def probe(self, executable_prefix: list[str] | None) -> bool:
        return bool(executable_prefix)

    def new_parser(self) -> AgentEventParser:
        return ClaudeJsonlParser()

    def build_command(
        self,
        profile: AgentProfile,
        executable_prefix: list[str],
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        native_session_id: str | None = None,
        invocation_options: Mapping[str, Any] | None = None,
        action: str = "continue",
        manual_approval: bool = False,
    ) -> list[str]:
        if profile.provider != self.provider:
            raise ValueError("Agent profile does not belong to the Claude Code adapter")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be non-empty text")
        if "\x00" in prompt:
            raise ValueError("prompt cannot contain NUL bytes")
        if len(prompt) > MAX_AGENT_PROMPT_CHARS:
            raise ValueError(f"prompt is limited to {MAX_AGENT_PROMPT_CHARS} characters")
        if not isinstance(cwd, str) or not cwd:
            raise ValueError("cwd must be text")
        profile.validate_sandbox(sandbox)
        if native_session_id is not None and (
            not isinstance(native_session_id, str)
            or not NATIVE_SESSION_ID.fullmatch(native_session_id)
        ):
            raise ValueError("native_session_id is invalid")
        if action not in self.run_options.actions:
            raise NotImplementedError("Claude Code supports continue and fork actions only")
        if action == FORK and native_session_id is None:
            raise ValueError("fork requires a bound native session id")
        permission_mode, tools = self._SANDBOX_POLICY[sandbox]
        if manual_approval:
            # Claude asks before anything its rules do not allow; the caller answers over stdio.
            permission_mode = "default"
        if profile.claude_command_mode == "trusted-shell":
            if sandbox != "workspace-write":
                raise PermissionError("Claude trusted-shell requires workspace-write")
        command = [
            *executable_prefix,
            "-p",
            # --tools accepts a variadic list.  If the prompt is appended at
            # the end, Claude consumes it as another tool name and reports
            # that --print received no input.  Bind the prompt directly to
            # -p before adding any variadic options.  With manual approval
            # the prompt goes in on stdin as the first user message.
            *(("--input-format", "stream-json", "--permission-prompt-tool", "stdio")
              if manual_approval else (prompt,)),
            "--output-format",
            "stream-json",
            "--verbose",
            # --restricted would also hide the user's authentication and gateway settings.
            "--safe-mode",
            "--no-chrome",
            "--strict-mcp-config",
            "--disable-slash-commands",
            # Before --tools: its variadic list would swallow later values.
            *self.run_options.arguments(invocation_options),
            "--permission-mode",
            permission_mode,
            "--tools",
            tools,
        ]
        if profile.claude_command_mode == "trusted-shell":
            # Windows builds name the shell tool PowerShell; others Bash.
            # trusted-shell pre-approves both instead of leaving each command
            # to auto mode's own judgement.
            command.extend(("--allowedTools", "Bash,PowerShell"))
        if native_session_id:
            command.extend(("--resume", native_session_id))
            if action == FORK:
                # A new conversation starts from a copy; the original file is untouched.
                command.append("--fork-session")
        return command
