"""Agent run inspection, events, results and cancellation."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import re
import time
from typing import Any

from .agent_adapters import redact_text
from .agents import AgentRunState, AgentSessionState
from .agent_runtime_support import _bounded_int, _truncate_utf8, MAX_COMMAND_OUTPUT_BYTES

@dataclass(frozen=True)
class AgentRunQueriesDependencies:
    agent_run_payload: Callable[..., Any]
    authorize_runtime_result: Callable[..., Any]
    get_agent_session: Callable[..., Any]
    load_runtime_run: Callable[..., Any]
    refresh_agent_run: Callable[..., Any]
    processes: Any
    store: Callable[..., Any]


class AgentRunQueries:
    def __init__(self, dependencies: AgentRunQueriesDependencies):
        self.dependencies = dependencies

    def get_agent_run(self, session_id: str, run_id: str, *, for_control: bool = False) -> tuple[AgentSessionState, AgentRunState]:
        session = self.dependencies.get_agent_session(session_id)
        if not isinstance(run_id, str) or not re.fullmatch(r"run_[0-9a-f]{32}", run_id):
            raise ValueError("run_id is invalid")
        run = session.runs.get(run_id)
        if run is None:
            if self.dependencies.store() is not None:
                run=self.dependencies.load_runtime_run(session,run_id)
                return session,run
            raise FileNotFoundError("Agent run was not found in this session")
        if self.dependencies.store() is not None and not for_control:
            self.dependencies.authorize_runtime_result(run.historical_authority)
        return session, run

    def agent_run_inspect(self, session_id: str, run_id: str) -> dict[str, Any]:
        session, run = self.get_agent_run(session_id, run_id)
        status = self.dependencies.refresh_agent_run(session, run)
        with run.lock:
            return self.dependencies.agent_run_payload(session, run, status)

    def agent_run_events(
        self,
        session_id: str,
        run_id: str,
        after_seq: int = 0,
        limit: int = 100,
        max_bytes: int = 64 * 1024,
        wait_ms: int = 0,
    ) -> dict[str, Any]:
        after = _bounded_int(after_seq, minimum=0, maximum=1_000_000, label="after_seq")
        page_limit = _bounded_int(limit, minimum=1, maximum=500, label="limit")
        byte_limit = _bounded_int(max_bytes, minimum=1, maximum=MAX_COMMAND_OUTPUT_BYTES, label="max_bytes")
        wait = _bounded_int(wait_ms, minimum=0, maximum=10_000, label="wait_ms")
        session, run = self.get_agent_run(session_id, run_id)
        deadline = time.monotonic() + (wait / 1000)
        while True:
            status = self.dependencies.refresh_agent_run(session, run)
            with run.lock:
                available_from = run.events[0].seq if run.events else run.parser.next_seq
                effective_after = max(after, available_from)
                candidates = [event for event in run.events if event.seq >= effective_after]
                terminal = run.state not in {"queued", "starting", "running"}
            if candidates or terminal or time.monotonic() >= deadline:
                break
            time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))

        selected: list[dict[str, Any]] = []
        used = 0
        required_bytes_for_next_event: int | None = None
        with run.lock:
            available_from = run.events[0].seq if run.events else run.parser.next_seq
            effective_after = max(after, available_from)
            for event in run.events:
                if event.seq < effective_after:
                    continue
                payload = event.as_dict()
                size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                if len(selected) >= page_limit or used + size > byte_limit:
                    required_bytes_for_next_event = size
                    break
                selected.append(payload)
                used += size
            next_seq = selected[-1]["seq"] + 1 if selected else effective_after
            has_more = any(event.seq >= next_seq for event in run.events)
            return {
                "session_id": session.session_id,
                "provider": session.provider,
                "run_id": run.run_id,
                "state": run.state,
                "native_session_id": run.native_session_id or session.native_session_id,
                "events": selected,
                "available_from_seq": available_from,
                "next_seq": next_seq,
                "has_more": has_more,
                "required_bytes_for_next_event": required_bytes_for_next_event,
                "cursor_gap": after < available_from,
                "truncated": bool(status.get("stdout_truncated")) or after < available_from,
            }

    def agent_run_result(
        self, session_id: str, run_id: str, max_bytes: int = 64 * 1024
    ) -> dict[str, Any]:
        maximum = _bounded_int(
            max_bytes, minimum=1, maximum=MAX_COMMAND_OUTPUT_BYTES, label="max_bytes"
        )
        session, run = self.get_agent_run(session_id, run_id)
        status = self.dependencies.refresh_agent_run(session, run)
        with run.lock:
            message = run.parser.final_message
            result = None
            truncated = False
            if message is not None:
                result, truncated, _ = _truncate_utf8(message, maximum)
            return {
                **self.dependencies.agent_run_payload(session, run, status),
                "result": result,
                "truncated": truncated,
                "max_bytes": maximum,
            }

    def agent_run_cancel(self, session_id: str, run_id: str, reason: str = "") -> dict[str, Any]:
        session, run = self.get_agent_run(session_id, run_id,for_control=True)
        status = self.dependencies.refresh_agent_run(session, run)
        if run.historical or run.state not in {"queued", "starting", "running"}:
            safe_reason, _ = redact_text(reason or "run already finished", 1024)
            return {
                **self.dependencies.agent_run_payload(session, run, status),
                "already_finished": True,
                "reason": safe_reason,
            }
        run.cancelled = True
        run.terminal_override = "cancelled"
        self.dependencies.processes.stop(run.process_id, force=True)
        status = self.dependencies.refresh_agent_run(session, run)
        safe_reason, _ = redact_text(reason or "cancelled by caller", 1024)
        return {
            **self.dependencies.agent_run_payload(session, run, status),
            "already_finished": False,
            "reason": safe_reason,
        }
