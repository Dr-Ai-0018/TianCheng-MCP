from __future__ import annotations

from dataclasses import replace
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tiancheng_mcp.agents import (
    MAX_AGENT_EVENTS,
    AgentProfileRegistry,
    AgentRunState,
    load_agent_profile_definitions,
)
from tiancheng_mcp.agent_adapters import (
    AdapterCapabilities,
    AgentAdapter,
    AgentProfile,
    NormalizedEvent,
    redact_text,
)
from tiancheng_mcp.claude_adapter import ClaudeCodeAdapter, ClaudeJsonlParser
from tiancheng_mcp.codex_adapter import CodexAdapter, CodexJsonlParser
from tiancheng_mcp.codex_options import merge_codex_options, normalize_codex_options
from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.policy import AccessPolicy, AccessRule
from tiancheng_mcp.security import WorkspaceSecurityError
from tiancheng_mcp.service import TianChengService


TERMINAL_STATES = {
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "aborted_on_shutdown",
}


def _wait_for_run(
    service: TianChengService, session_id: str, run_id: str, timeout: float = 5
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    inspected: dict[str, object] = {}
    while time.monotonic() < deadline:
        inspected = service.agent_run_inspect(session_id, run_id)
        if inspected["state"] in TERMINAL_STATES:
            return inspected
        time.sleep(0.05)
    raise AssertionError(f"agent run did not finish: {inspected}")


class _FakeParser:
    def __init__(self) -> None:
        self.next_seq = 0
        self.native_session_id: str | None = None
        self.final_message: str | None = None

    def _event(self, event_type: str, summary: str) -> NormalizedEvent:
        event = NormalizedEvent(self.next_seq, event_type, summary, {})
        self.next_seq += 1
        return event

    def feed_line(self, line: str) -> NormalizedEvent | None:
        if line.startswith("SESSION:"):
            self.native_session_id = line.removeprefix("SESSION:")
            return self._event("session_started", "Fake session started")
        if line.startswith("MESSAGE:"):
            self.final_message = line.removeprefix("MESSAGE:")
            return self._event("agent_message", self.final_message)
        return None

    def synthetic_event(
        self,
        event_type: str,
        summary_value: object,
        data: dict[str, object] | None = None,
    ) -> NormalizedEvent:
        event = NormalizedEvent(
            self.next_seq,
            event_type,
            str(summary_value),
            {str(key): str(value) for key, value in (data or {}).items()},
        )
        self.next_seq += 1
        return event



class _FakeAdapter:
    provider = "fake"
    display_name = "Fake Agent"
    command = "fake-agent"
    capabilities = AdapterCapabilities(resume=True)

    def profiles(self) -> tuple[AgentProfile, ...]:
        return (
            AgentProfile(
                name="fake-default",
                provider=self.provider,
                command=self.command,
                provider_profile="default",
            ),
        )

    def probe(self, executable_prefix: list[str] | None) -> bool:
        return bool(executable_prefix)

    def new_parser(self) -> _FakeParser:
        return _FakeParser()

    def build_command(
        self,
        profile: AgentProfile,
        executable_prefix: list[str],
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        native_session_id: str | None = None,
        invocation_options: dict[str, object] | None = None,
        action: str = "continue",
    ) -> list[str]:
        assert profile.provider == self.provider
        assert cwd
        assert not invocation_options
        assert action == "continue"
        profile.validate_sandbox(sandbox)
        return [*executable_prefix, native_session_id or "new", prompt]



class _BadPrefixAdapter(_FakeAdapter):
    def build_command(
        self,
        profile: AgentProfile,
        executable_prefix: list[str],
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        native_session_id: str | None = None,
        invocation_options: dict[str, object] | None = None,
        action: str = "continue",
    ) -> list[str]:
        return ["unregistered-executable", prompt]


def _fake_agent_service(workspace, tmp_path, policy):
    script = tmp_path / "fake_policy_agent.py"
    script.write_text(
        "import os, sys\n"
        "native_id = sys.argv[1]\n"
        "if native_id == 'new':\n"
        "    native_id = 'native_policy_1'\n"
        "print('SESSION:' + native_id, flush=True)\n"
        "print('MESSAGE:' + os.getcwd(), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True, access_policy=policy
    )
    service._exec_commands["fake-agent"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(
        service._exec_commands, adapters=(_FakeAdapter(),)
    )
    return service
