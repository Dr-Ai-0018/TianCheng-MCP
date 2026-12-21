"""Opt-in Pi Coding Agent adapter.

read-only runs Pi with ``--no-tools``; workspace-write keeps Pi's own default
tools, and each shell call is recorded (see ``pi_commands``).

Each tc session keeps one Pi conversation: the first run takes the ID from Pi's
session header, later runs reopen it with ``--session <id>``. Pi exits with an
error when that conversation is gone, and a different header ID fails the run.
An attached catalog conversation continues the same way; ``fork`` starts a new
conversation from a copy with ``--fork <id>`` and binds the session to it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

from .agent_adapters import (
    synthetic_event,
    AdapterCapabilities,
    AgentProfile,
    HistoryHome,
    DiscoveryContext,
    MAX_AGENT_PROMPT_CHARS,
    MAX_EVENT_DATA_BYTES,
    NormalizedEvent,
    observe_parser_event,
    redact_text,
)
from .agent_usage import UsageMeter, total
from .pi_catalog import HISTORY
from .pi_commands import PiShellTracker
from .pi_options import FORK, RULES as RUN_OPTIONS, routing_arguments
from .pi_profile import MODEL as _MODEL, PROVIDER as _PROVIDER, RULES as PROFILE_RULES

# Pi session IDs are UUIDs; a full UUID also keeps Pi's prefix lookup exact.
NATIVE_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


class PiJsonlParser:
    """Keep bounded public events; never forward raw Pi messages or tool data."""

    strict_protocol = True
    # A continued run must report the conversation it was asked to reopen.
    keeps_native_session_id = True

    def __init__(self) -> None:
        self.next_seq = 0
        self.native_session_id: str | None = None
        self.final_message: str | None = None
        self.done = False
        self.policy_violation = False
        self.reported_error = False
        self.update_count = 0
        self.commands = PiShellTracker()
        self.usage = UsageMeter("pi:message_end.message.usage")

    def feed_line(self, line: str) -> NormalizedEvent | None:
        if not isinstance(line, str) or not line.strip():
            return None
        if len(line) > 256 * 1024:
            self.policy_violation = True
            return self.synthetic_event("error", "Pi protocol line exceeded limit")
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict):
            return None
        kind = raw.get("type")
        if kind == "session":
            candidate = raw.get("id")
            if isinstance(candidate, str) and NATIVE_SESSION_ID.fullmatch(candidate):
                self.native_session_id = candidate
            return self.synthetic_event("thread_started", "Pi run started")
        if kind == "message_update":
            # Keep the caller informed during long generations without
            # forwarding text deltas, thinking, or provider payloads.
            self.update_count += 1
            if self.update_count % 32 == 0:
                return self.synthetic_event("status", "Pi response is still streaming")
            return None
        shell = self.commands.observe(raw)
        if shell is not None:
            # The tracker already redacted and bounded the data; keep exit codes as integers.
            event_type, summary_value, data, clipped = shell
            summary, summary_clipped = redact_text(summary_value)
            event = NormalizedEvent(self.next_seq, event_type, summary, data, clipped or summary_clipped)
            self.next_seq += 1
            observe_parser_event(self, event, raw)
            return event
        if kind == "message_end":
            message = raw.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                return None
            self._record_usage(message)
            content = message.get("content")
            if not isinstance(content, list):
                return None
            if message.get("stopReason") in {"error", "aborted"}:
                # 1.x reports model failures here, then may retry the turn;
                # partial text from a failed attempt is never the answer.
                self.final_message = None
                return self.synthetic_event("status", "Pi model request failed")
            text = "\n".join(
                block["text"] for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
            if text:
                safe, clipped = redact_text(text, MAX_EVENT_DATA_BYTES)
                self.final_message = safe
                event = self.synthetic_event("agent_message", safe, {"text": safe})
                if clipped:
                    return NormalizedEvent(
                        event.seq, event.type, event.summary, event.data, True,
                        event.created_epoch,
                    )
                return event
            return None
        if kind == "agent_end" and raw.get("willRetry") is True:
            return self.synthetic_event("status", "Pi is retrying the model request")
        if kind in {"agent_end", "agent_settled"} and not self.done:
            # 1.x ends with agent_settled after any retries; older builds stop at agent_end.
            self.done = True
            if raw.get("aborted") is True or self.final_message is None:
                return self.synthetic_event("error", "Pi run ended without a response")
            return self.synthetic_event("completed", "Pi run completed")
        if kind == "error":
            self.reported_error = True
            return self.synthetic_event("error", "Pi reported an error")
        return None

    def _record_usage(self, message: dict) -> None:
        # Every model call counts, failed attempts included. input excludes cache reads and writes.
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        provider, model = message.get("provider"), message.get("model")
        self.usage.record(
            model=f"{provider}/{model}" if isinstance(provider, str) and isinstance(model, str) else None,
            input_tokens=total(usage.get("input"), usage.get("cacheRead"), usage.get("cacheWrite")),
            cache_read_tokens=usage.get("cacheRead"), cache_write_tokens=usage.get("cacheWrite"),
            output_tokens=usage.get("output"), reasoning_tokens=usage.get("reasoning"))

    def synthetic_event(
        self, event_type: str, summary_value: object, data: dict[str, Any] | None = None
    ) -> NormalizedEvent:
        return synthetic_event(self, event_type, summary_value, data)


class PiAdapter:
    provider = "pi"
    display_name = "Pi Coding Agent"
    short_label = "Pi"
    command = "pi"
    history_home = HistoryHome("PI_CODING_AGENT_DIR", ".pi/agent", "sessions")
    history_reader = HISTORY
    exec_builtin = False
    profile_rules = PROFILE_RULES
    run_options = RUN_OPTIONS
    capabilities = AdapterCapabilities(
        attach=True,
        resume=True,
        fork=True,
        entry_change_error="Pi CLI entry changed since service startup",
    )
    tested_cli_version = "1.5.2"

    def profiles(self) -> tuple[AgentProfile, ...]:
        # Pi has no implicit model or credential. A local profile is required.
        return ()

    def discover_command(self, context: DiscoveryContext) -> list[str] | None:
        """Pi runs only from an operator-configured ``cli.js`` under trusted Node."""
        if context.configured_entry is None:
            return None
        entry = Path(context.configured_entry)
        if not entry.is_absolute() or entry.suffix.casefold() != ".js":
            raise ValueError("Pi CLI entry must be an absolute JavaScript file")
        if not entry.is_file():
            raise ValueError("Pi CLI entry must be an existing regular file")
        for component in (entry, *entry.parents):
            if component.is_symlink() or (
                hasattr(component, "is_junction") and component.is_junction()
            ):
                raise ValueError("Pi CLI entry cannot traverse a link or junction")
        resolved = entry.resolve(strict=True)
        if entry.is_relative_to(context.workspace) or resolved.is_relative_to(context.workspace):
            raise PermissionError("Pi CLI entry cannot be inside the workspace")
        if not context.node:
            raise RuntimeError("Pi CLI entry requires a trusted Node executable")
        return [*context.node, str(resolved)]

    def probe(self, executable_prefix: list[str] | None) -> bool:
        return bool(executable_prefix)

    def new_parser(self) -> PiJsonlParser:
        return PiJsonlParser()

    def build_command(
        self, profile: AgentProfile, executable_prefix: list[str], *,
        prompt: str, cwd: str, sandbox: str,
        native_session_id: str | None = None,
        invocation_options: Mapping[str, Any] | None = None,
        action: str = "continue",
    ) -> list[str]:
        if profile.provider != self.provider:
            raise ValueError("Agent profile does not belong to the Pi adapter")
        if not isinstance(prompt, str) or not prompt.strip() or prompt == "-":
            raise ValueError("prompt must be non-empty text")
        if "\x00" in prompt or len(prompt) > MAX_AGENT_PROMPT_CHARS:
            raise ValueError("prompt is invalid or too long")
        if not isinstance(cwd, str) or not cwd:
            raise ValueError("cwd must be text")
        profile.validate_sandbox(sandbox)
        if native_session_id is not None and (
            not isinstance(native_session_id, str)
            or not NATIVE_SESSION_ID.fullmatch(native_session_id)
        ):
            raise ValueError("native_session_id is invalid")
        if action not in self.run_options.actions:
            raise NotImplementedError("Pi supports continue and fork actions only")
        if action == FORK and native_session_id is None:
            raise ValueError("fork requires a bound native session id")
        if not profile.pi_provider or not _PROVIDER.fullmatch(profile.pi_provider):
            raise ValueError("Pi provider is invalid")
        if not profile.pi_model or not _MODEL.fullmatch(profile.pi_model):
            raise ValueError("Pi model is invalid")
        command = [
            *executable_prefix,
            *routing_arguments(profile.pi_provider, profile.pi_model, invocation_options),
            "--mode", "json",
            "--print", prompt,
            "--no-extensions",
            "--no-approve",
            "--no-context-files",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
        ]
        if sandbox == "read-only":
            command.append("--no-tools")
        # workspace-write keeps Pi's own default tools (read, bash, edit, write);
        # Pi itself decides what they may touch. tc only records shell calls.
        if native_session_id and action == FORK:
            # A new conversation from a copy; the original file is untouched.
            command.extend(("--fork", native_session_id))
        elif native_session_id:
            # Unlike --session-id, --session exits instead of starting a new conversation.
            command.extend(("--session", native_session_id))
        return command
