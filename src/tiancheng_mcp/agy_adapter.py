"""Antigravity CLI (agy) adapter: read-only or workspace-write, continuation and fork.

``fork`` copies the bound conversation through agy's ACP server first (see
``agy_fork``), then runs the turn in print mode on the copy.

agy's headless ``-p`` defaults to Auto mode, which writes files, runs commands
and reads outside the workspace without asking. Every run therefore passes a
session-only ``--settings`` document (never saved):

* read-only: strict tool permission and an explicit deny for each tool
  category (agy ignores a bare ``*``); the parser fails the run if any tool
  other than web search completes.
* workspace-write: accept-edits mode plus agy's own terminal sandbox
  (``--sandbox``). File tools may write the workspace only; commands run in
  the sandbox with the workspace as their one writable folder; anything that
  would leave the sandbox needs approval, which headless print mode denies.
  The tiancheng-mcp directory is denied outright, and web, URL and MCP tools
  stay off. The parser fails the run if a tool outside the known file,
  command and search set completes.

This is agy's own permission layer, not tc's OS isolation.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

from .agent_options import CONTINUE
from .agent_adapters import (
    synthetic_event,
    AdapterCapabilities,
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
from .agy_commands import AgyCommandTracker
from .agy_fork import acp_fork
from .agy_profile import RULES as PROFILE_RULES
from .agy_catalog import HISTORY
from .agent_usage import UsageMeter, total
from .model_effort_options import ModelEffortOptions

DEFAULT_MODEL = "local-default"
_MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
# agy 1.5.25 --effort levels.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
FORK = "fork"
RUN_OPTIONS = ModelEffortOptions("agy", EFFORT_LEVELS, _MODEL, frozenset({CONTINUE, FORK}))
MAX_LINE_CHARS = 256 * 1024
# Completing these touches nothing on this machine; any other completed tool is a violation.
HARMLESS_TOOLS = frozenset({"search_web"})
# Tools a workspace-write run may complete; agy reports permission categories as tool names.
WRITE_MODE_TOOLS = HARMLESS_TOOLS | {"read_file", "write_file", "list_dir", "run_command"}
# Publish only recognized categories from agy's tool events, never arbitrary names.
PUBLIC_TOOL_CATEGORIES = WRITE_MODE_TOOLS | {"command", "unsandboxed", "read_url", "execute_url", "mcp"}
WRITE_MODE = "proceed-in-sandbox"
# Same convention as the CLI: the checkout holding config/, state/ and .env on Windows.
TC_ROOT = Path(__file__).resolve().parents[2]
# agy 1.5.9-1.5.14 prefix a deny-rule rejection this way; any other tool ERROR may have had effects.
DENIED_PREFIX = "permission check failed"
NO_TOOLS_SETTINGS = json.dumps({
    "toolPermission": "strict",
    "agentMode": "",
    "permissions": {"deny": [
        "command(*)", "unsandboxed(*)", "write_file(*)", "read_file(*)", "list_dir(*)",
        "read_url(*)", "execute_url(*)", "mcp(*)",
    ]},
}, separators=(",", ":"))


def _rule_path(path: Path) -> str:
    text = str(path).replace("\\", "/")
    if "(" in text or ")" in text:
        raise ValueError("agy workspace-write paths cannot contain parentheses")
    return text


def write_settings(cwd: str) -> str:
    """Settings for one workspace-write run in ``cwd``; agy needs drive-letter paths."""
    workspace = Path(cwd).resolve()
    if not workspace.is_absolute():
        raise ValueError("agy workspace must be an absolute path")
    if workspace == TC_ROOT or TC_ROOT in workspace.parents:
        raise PermissionError("agy workspace-write cannot run inside the tiancheng-mcp directory")
    return json.dumps({
        "toolPermission": WRITE_MODE,
        "agentMode": "accept-edits",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "permissions": {
            # The sandbox makes a folder writable for commands only through an allow rule.
            "allow": [f"write_file({_rule_path(workspace)})"],
            "deny": [f"read_file({_rule_path(TC_ROOT)})",
                     "read_url(*)", "execute_url(*)", "mcp(*)"],
        },
    }, separators=(",", ":"))


class AgyJsonlParser:
    """Keep bounded public events; never forward tool payloads or response deltas."""

    strict_protocol = True
    keeps_native_session_id = True

    def __init__(self) -> None:
        self.next_seq = 0
        self.native_session_id: str | None = None
        self.final_message: str | None = None
        self.done = False
        self.policy_violation = False
        self.permission_denied = False
        self.reported_error = False
        self.update_count = 0
        # Taken from agy's own init event; anything else is treated as read-only.
        self.allowed_tools = HARMLESS_TOOLS
        # The result's usage covers the whole conversation; each step's covers this run.
        self.usage = UsageMeter("agy:step_update.usage")
        self.commands = AgyCommandTracker()
        # Set for a fork: the copy agy must open; agy silently starts afresh on a missing id.
        self.expected_native_id: str | None = None

    def feed_line(self, line: str) -> NormalizedEvent | None:
        if not isinstance(line, str) or not line.strip():
            return None
        if len(line) > MAX_LINE_CHARS:
            self.policy_violation = True
            return self.synthetic_event("error", "agy protocol line exceeded limit")
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict):
            return None
        kind = raw.get("event")
        body = raw.get(kind) if isinstance(kind, str) and isinstance(raw.get(kind), dict) else {}
        if kind == "init":
            candidate = raw.get("conversation_id")
            if isinstance(candidate, str) and NATIVE_SESSION_ID.fullmatch(candidate):
                self.native_session_id = candidate
            if self.expected_native_id is not None and candidate != self.expected_native_id:
                self.policy_violation = True
                return self.synthetic_event("error", "agy did not open the forked conversation")
            if body.get("permission_mode") == WRITE_MODE:
                self.allowed_tools = WRITE_MODE_TOOLS
            # The model agy actually runs (a --model option or the profile's).
            model = body.get("model")
            data = {"model": model} if isinstance(model, str) and _MODEL.fullmatch(model) else None
            self.usage.note_model(model)
            return self.synthetic_event("thread_started", "agy conversation started", data)
        if kind == "step_update":
            return self._step(body)
        if kind == "result":
            self.done = True
            status = body.get("status")
            finished_reason = body.get("finished_reason")
            # A finished_reason (print_timeout, interrupted, error) marks an early stop.
            if status == "SUCCESS" and isinstance(body.get("response"), str) and not finished_reason:
                text = body["response"].strip()
                if text:
                    safe, clipped = redact_text(text, MAX_EVENT_DATA_BYTES)
                    self.final_message = safe
                    event = self.synthetic_event("agent_message", safe, {"text": safe})
                    return NormalizedEvent(event.seq, event.type, event.summary, event.data,
                                           clipped, event.created_epoch) if clipped else event
            self.reported_error = True
            if self.permission_denied:
                return self.synthetic_event("error", "agy permission denied the request and produced no response")
            reason = finished_reason or ("empty response" if status == "SUCCESS" else status or "unknown")
            return self.synthetic_event("error", f"agy run ended without a response ({reason})")
        return None

    def _step(self, body: dict) -> NormalizedEvent | None:
        usage = body.get("usage")
        if isinstance(usage, dict):
            step = body.get("step_index")
            # Input excludes cache reads; thinking is part of output. agy reports no cache writes.
            self.usage.record(step if type(step) is int else None,
                              input_tokens=total(usage.get("input_tokens"), usage.get("cache_read_tokens")),
                              cache_read_tokens=usage.get("cache_read_tokens"),
                              output_tokens=usage.get("output_tokens"),
                              reasoning_tokens=usage.get("thinking_tokens"))
        if body.get("step_type") == "tool":
            state, tool = body.get("state"), body.get("tool_name")
            if state not in {"DONE", "ERROR"}:
                # A command the run may complete is announced when it starts.
                if isinstance(tool, str) and tool in self.allowed_tools:
                    shell = self.commands.observe(body)
                    return None if shell is None else self._command_event(shell)
                return None
            info = body.get("tool_info") if isinstance(body.get("tool_info"), dict) else {}
            error = info.get("error") if isinstance(info.get("error"), dict) else {}
            message = error.get("message")
            if state == "ERROR" and isinstance(message, str) and message.startswith(DENIED_PREFIX):
                self.permission_denied = True
                closed = self.commands.denied(body)
                if closed is not None:
                    return self._command_event(closed)
                category = tool if isinstance(tool, str) and tool in PUBLIC_TOOL_CATEGORIES else "unknown tool"
                return self.synthetic_event("status", f"agy permission denied: {category}")
            if isinstance(tool, str) and tool in self.allowed_tools:
                shell = self.commands.observe(body)
                return None if shell is None else self._command_event(shell)
            # Completed, or failed for another reason after it may have run.
            self.policy_violation = True
            return self.synthetic_event("error", "agy tool execution is disabled")
        if body.get("step_type") == "agent_response":
            # Sparse progress only; deltas and thinking are never forwarded.
            self.update_count += 1
            if self.update_count % 32 == 0:
                return self.synthetic_event("status", "agy response is still streaming")
        return None

    def _command_event(self, shell: tuple) -> NormalizedEvent:
        # The tracker already redacted and bounded the data; keep exit codes as integers.
        event_type, summary_value, data, clipped = shell
        summary, summary_clipped = redact_text(summary_value)
        event = NormalizedEvent(self.next_seq, event_type, summary, data, clipped or summary_clipped)
        self.next_seq += 1
        # The step index pairs a command's start with its end in the execution record.
        observe_parser_event(self, event, {"item": {"id": data["item_id"]}})
        return event

    def synthetic_event(
        self, event_type: str, summary_value: object, data: dict[str, Any] | None = None
    ) -> NormalizedEvent:
        return synthetic_event(self, event_type, summary_value, data)


class AgyAdapter:
    provider = "agy"
    display_name = "Antigravity CLI"
    short_label = "agy"
    command = "agy"
    history_home = HistoryHome(None, ".gemini", "antigravity-cli")
    history_reader = HISTORY
    exec_builtin = False
    profile_rules = PROFILE_RULES
    run_options = RUN_OPTIONS
    capabilities = AdapterCapabilities(attach=True, resume=True, stream=True, cancel=True, fork=True)
    tested_cli_version = "1.5.14"

    def profiles(self) -> tuple[AgentProfile, ...]:
        return (AgentProfile(
            name="agy-default", provider=self.provider, command=self.command,
            provider_profile=DEFAULT_MODEL,
        ),)

    def discover_command(self, context: DiscoveryContext) -> list[str] | None:
        return native_executable(self.command)

    def probe(self, executable_prefix: list[str] | None) -> bool:
        return bool(executable_prefix)

    def new_parser(self) -> AgyJsonlParser:
        return AgyJsonlParser()

    def fork_native_session(self, prefix: list[str], native_session_id: str | None, *,
                            cwd: str, environment: Mapping[str, str] | None) -> str:
        """Copy the bound conversation before a fork run; the run then continues the copy."""
        if native_session_id is None:
            raise ValueError("fork requires a bound native session id")
        return acp_fork(prefix, native_session_id, cwd=cwd, environment=environment)

    def build_command(
        self, profile: AgentProfile, executable_prefix: list[str], *,
        prompt: str, cwd: str, sandbox: str,
        native_session_id: str | None = None,
        invocation_options: Mapping[str, Any] | None = None,
        action: str = "continue",
    ) -> list[str]:
        if profile.provider != self.provider:
            raise ValueError("Agent profile does not belong to the agy adapter")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be non-empty text")
        if "\x00" in prompt or len(prompt) > MAX_AGENT_PROMPT_CHARS:
            raise ValueError("prompt is invalid or too long")
        if not isinstance(cwd, str) or not cwd:
            raise ValueError("cwd must be text")
        profile.validate_sandbox(sandbox)
        if action not in self.run_options.actions:
            raise NotImplementedError("agy supports continue and fork actions only")
        if native_session_id is not None and (
            not isinstance(native_session_id, str)
            or not NATIVE_SESSION_ID.fullmatch(native_session_id)
        ):
            raise ValueError("native_session_id is invalid")
        if action == FORK and native_session_id is None:
            # The fork step already made the copy; this is its id.
            raise ValueError("fork requires a bound native session id")
        model = profile.provider_profile
        if model != DEFAULT_MODEL and not _MODEL.fullmatch(model):
            raise ValueError("agy model is invalid")
        command = [
            *executable_prefix,
            # "=" binds the prompt even when it starts with "-".
            f"--print={prompt}",
            "--output-format", "stream-json",
            "--disable-slash-commands",
            "--settings", NO_TOOLS_SETTINGS if sandbox == "read-only" else write_settings(cwd),
        ]
        if sandbox != "read-only":
            command.append("--sandbox")
        # A model option replaces the profile's model for this run.
        command.extend(self.run_options.arguments(
            invocation_options, default_model=None if model == DEFAULT_MODEL else model))
        if native_session_id:
            command.extend(("--conversation", native_session_id))
        return command
