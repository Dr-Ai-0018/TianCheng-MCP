"""Agent protocol draining and terminal state."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Any

from .agent_adapters import ApprovalChannel, NormalizedEvent
from .agent_profile_rules import session_fields
from .agents import AgentRunState, AgentSessionState, MAX_AGENT_EVENTS
from .agent_runtime_support import MAX_COMMAND_OUTPUT_BYTES
from .process_manager import process_status, iso_timestamp
from .providers import profile_rules
from .protocol_stream import ProtocolStreamError


CHANGED_OUTSIDE = ("The conversation changed outside tc since tc last ran it; "
                   "this run continued from the changed conversation")


def changed_outside(run) -> dict[str, Any]:
    return ({"conversation_changed_outside": True, "warning": CHANGED_OUTSIDE}
            if run.conversation_changed_outside else {})


def _strict(parser) -> bool:
    """Parsers that must end with a clean, tool-free answer (Pi, agy): any gap or violation fails the run."""
    return getattr(parser, "strict_protocol", False) is True

@dataclass(frozen=True)
class AgentRunRefresherDependencies:
    authorize_runtime_result: Callable[..., Any]
    flush_manual_protocol: Callable[..., Any]
    process_output: Callable[..., Any]
    runtime_try: Callable[..., Any]
    save_runtime_run: Callable[..., Any]
    mark_conversation: Callable[..., Any]
    profiles: Callable[..., Any]
    processes: Any


class AgentRunRefresher:
    def __init__(self, dependencies: AgentRunRefresherDependencies):
        self.dependencies = dependencies

    @staticmethod
    def append_agent_event(run: AgentRunState, event: NormalizedEvent | None) -> None:
        if event is None:
            return
        with run.lock:
            if event.type == "command_completed":
                run.commands_observed += 1
                code = event.data.get("exit_code")
                if event.data.get("status") == "failed" or (type(code) is int and code != 0):
                    run.command_failures += 1
                elif type(code) is not int or event.data.get("status") != "completed":
                    run.commands_unknown += 1
            elif event.type == "error":
                run.provider_errors_observed += 1
            run.events.append(event)
            overflow = len(run.events) - MAX_AGENT_EVENTS
            if overflow > 0:
                del run.events[:overflow]

    def update_agent_native_binding(
        self, session: AgentSessionState, run: AgentRunState
    ) -> None:
        candidate = run.parser.native_session_id
        if not candidate:
            return
        run.native_session_id=candidate
        if run.invocation_summary.get("ephemeral"):
            return
        if run.action in {"fork", "review"}:
            session.native_session_id = candidate
            session.conversation_ref = None
            session.source_id = None
            return
        if (
            (session.conversation_ref is not None
             # agy silently opens a new conversation when the requested one is gone.
             or getattr(run.parser, "keeps_native_session_id", False) is True
             and session.native_session_id is not None)
            and session.native_session_id != candidate
        ):
            run.terminal_override = "failed"
            run.error_summary = (
                "Attached agent returned a different native session id"
            )
            try:
                self.dependencies.processes.stop(run.process_id, force=True)
            except (FileNotFoundError, RuntimeError):
                pass
            return
        session.native_session_id = candidate

    def refresh_agent_run(self, session: AgentSessionState, run: AgentRunState) -> dict[str, Any]:
        with run.lock:
            if run.historical:
                self.dependencies.authorize_runtime_result(run.historical_authority)
                return dict(run.final_process_status)
            profile = self.dependencies.profiles().get(session.profile)
            adapter = self.dependencies.profiles().adapter_for_profile(profile)
            if profile.provider != session.provider or adapter.provider != session.provider:
                raise RuntimeError("Agent session provider binding does not match its profile")
            display_name = adapter.display_name
            if run.final_process_status is not None:
                return dict(run.final_process_status)
            record = self.dependencies.processes.get(run.process_id)
            status = self.drain_protocol(run, record, display_name)
            meter = getattr(run.parser, "usage", None)
            if meter is not None:
                run.usage = meter.as_dict()
            self.update_agent_native_binding(session, run)

            status, terminal = self.update_terminal_state(run, record, status, display_name)
            if terminal and record.finished.is_set():
                status = process_status(record)
                if run.observation is not None:
                    outcomes = self.agent_outcomes(run, status)
                    run.observation.finished(state=run.state, code=status.get('exit_code'),
                        commands=outcomes['commands'], provider_errors=run.provider_errors_observed,
                        output_gap=run.output_gap_observed)
                run.final_process_status = dict(status)
                # Agent events and provider summaries are the retained result;
                # raw pipes/buffers are private and no longer needed afterwards.
                self.dependencies.processes.retire(run.process_id, run.final_process_status)
                self.dependencies.mark_conversation(session)
            self.dependencies.runtime_try(lambda:self.dependencies.save_runtime_run(session,run,status))
            return status

    @staticmethod
    def agent_outcomes(run: AgentRunState, status: dict[str, Any]) -> dict[str, Any]:
        return {
            "process": {"state": run.state, "exit_code": status.get("exit_code")},
            "provider_errors_observed": run.provider_errors_observed,
            "commands": {
                "status": (
                    "failures_observed" if run.command_failures else
                    "unknown" if not run.commands_observed or run.commands_unknown or run.output_gap_observed else
                    "no_failures_observed"
                ),
                "completed_events": run.commands_observed,
                "failed_events": run.command_failures,
                "unknown_events": run.commands_unknown,
                "output_gap_observed": run.output_gap_observed,
                "coverage": "observed_command_events_only",
            },
            "task": "unverified",
        }

    def agent_run_payload(
        self,
        session: AgentSessionState,
        run: AgentRunState,
        status: dict[str, Any],
    ) -> dict[str, Any]:
        with run.lock:
            available_from = run.events[0].seq if run.events else run.parser.next_seq
            return {
                "session_id": session.session_id,
                "provider": session.provider,
                "run_id": run.run_id,
                "state": run.state,
                "native_session_id": run.native_session_id or session.native_session_id,
                "event_count": len(run.events),
                "available_from_seq": available_from,
                "next_seq": run.parser.next_seq,
                "result_ready": run.state not in {"queued", "running", "starting"},
                "has_result": run.parser.final_message is not None,
                "error": run.error_summary,
                "options": dict(run.invocation_summary),
                "run_action": run.action,
                "codex_options": dict(run.invocation_summary),  # deprecated-alias
                "codex_action": run.action,  # deprecated-alias
                "runtime_context": dict(run.runtime_context),
                **session_fields(profile_rules(session.provider), session.profile_options, session.sandbox),
                "outcomes": self.agent_outcomes(run, status),
                "usage": dict(run.usage) if run.usage else None,
                **changed_outside(run),
                "pending_approval_count": len(run.parser.pending) if isinstance(run.parser, ApprovalChannel) else 0,
                "created_at": iso_timestamp(run.created_epoch),
                "ended_at": iso_timestamp(run.ended_epoch) if run.ended_epoch else None,
                "runtime_seconds": status["runtime_seconds"],
                "max_runtime_seconds": status["max_runtime_seconds"],
                "exit_code": status.get("exit_code"),
                **({'historical':True,'live_control_available':False,
                    'result_availability':run.result_availability,'result_projection':run.result_projection,
                    'recovery_reason':run.recovery_reason} if run.historical else {}),
            }

    def drain_protocol(self, run, record, display_name):
        if record.output_drain_incomplete and not run.output_gap_observed:
            run.output_gap_observed = True
            self.append_agent_event(run, run.parser.synthetic_event("status",
                "Agent output drain did not reach EOF", {"reason": "output_drain_incomplete"}))
            if _strict(run.parser) or isinstance(run.parser, ApprovalChannel):
                run.terminal_override = "failed"
                run.error_summary = "Agent protocol output drain incomplete"
                if isinstance(run.parser, ApprovalChannel):
                    run.parser.fail(run.error_summary)
        while True:
            status = process_status(record)
            chunk, next_offset, gap = record.protocol_stdout(run.stdout_offset, MAX_COMMAND_OUTPUT_BYTES)
            run.stdout_offset = next_offset
            if gap:
                run.output_gap_observed = True
                run.protocol_stream.reset_after_gap()
                if _strict(run.parser):
                    run.terminal_override = "failed"
                    run.error_summary = f"{display_name} protocol output was lost"
                    self.dependencies.processes.stop(run.process_id, force=True)
                if isinstance(run.parser, ApprovalChannel):
                    run.parser.fail("Manual protocol output lost")
                self.append_agent_event(run, run.parser.synthetic_event("status",
                    f"{display_name} stdout exceeded the retained process buffer",
                    {"reason": "stdout_cursor_gap"}))
            with record.lock:
                exhausted = run.stdout_offset >= record.stdout_total
            final = not status["running"] and exhausted
            try:
                lines = run.protocol_stream.feed(chunk, final=final)
                for line in lines:
                    self.append_agent_event(run, run.parser.feed_line(line))
            except ProtocolStreamError as exc:
                run.terminal_override = "failed"
                run.error_summary = str(exc)
                self.append_agent_event(run, run.parser.synthetic_event("error", str(exc)))
                if _strict(run.parser):
                    run.parser.policy_violation = True
                if isinstance(run.parser, ApprovalChannel):
                    run.parser.fail(str(exc))
                self.dependencies.processes.stop(run.process_id, force=True)
                break
            status = process_status(record)
            with record.lock:
                exhausted = run.stdout_offset >= record.stdout_total
            if status["running"] or (exhausted and run.protocol_stream.finished):
                break
        if _strict(run.parser) and run.parser.policy_violation:
            run.terminal_override = "failed"
            run.error_summary = f"{display_name} emitted a forbidden tool or oversized protocol line"
            self.dependencies.processes.stop(run.process_id, force=True)
        if isinstance(run.parser, ApprovalChannel):
            try:
                if self.dependencies.processes.status(run.process_id)["running"]:
                    self.dependencies.flush_manual_protocol(run)
                else:
                    run.parser.observation_delivery_failed()
                    run.parser.outgoing.clear()
            except (RuntimeError, OSError):
                if not run.parser.done and self.dependencies.processes.status(run.process_id)["running"]:
                    self.append_agent_event(run, run.parser.fail("Manual protocol connection closed"))
            if run.parser.done in {"failed", "cancelled"}:
                run.terminal_override = run.parser.done
                run.error_summary = run.parser.failure_message
                self.dependencies.processes.stop(run.process_id, force=True)
        return status

    def update_terminal_state(self, run, record, status, display_name):
        # Use the coherent state from the drain loop. If the process exits
        # just afterwards, its completion callback performs the final drain.
        if run.terminal_override is not None and record.finished.is_set():
            status = process_status(record)
        if run.terminal_override is not None:
            run.state = run.terminal_override
        elif status["state"] == "timed_out":
            run.state = "timed_out"
        elif status["state"] == "stopped":
            run.state = "cancelled"
        elif status["running"]:
            run.state = "running"
        elif status.get("exit_code") == 0:
            run.state = "succeeded"
        else:
            run.state = "failed"

        terminal = run.state not in {"queued", "running"}
        if terminal and isinstance(run.parser, ApprovalChannel):
            run.parser._withdraw_observation()
            run.parser.pending.clear()
            if run.state == "succeeded" and run.parser.done != "succeeded":
                run.state = "failed"
                run.error_summary = "App-server exited without a completed turn"
        if (terminal and _strict(run.parser)
            and run.state == "succeeded"
            and (not run.parser.done or run.parser.final_message is None
                 or run.parser.reported_error or run.parser.policy_violation
                 or run.output_gap_observed)):
            run.state = "failed"
            run.error_summary = f"{display_name} did not produce a valid completed assistant response"
        if terminal and run.ended_epoch is None:
            run.ended_epoch = time.time()
        if terminal and not run.terminal_event_emitted:
            stderr = self.dependencies.process_output(
                run.process_id,
                stream="stderr",
                max_bytes=MAX_COMMAND_OUTPUT_BYTES,
                after_bytes=run.stderr_offset,
            )
            run.stderr_offset = stderr["stderr_next_offset_bytes"]
            stderr_text = stderr.get("stderr", "").strip()
            if run.state in {"failed", "timed_out"}:
                fallback = run.error_summary or (
                    f"{display_name} run timed out"
                    if run.state == "timed_out"
                    else f"{display_name} exited with code {status.get('exit_code')}"
                )
                error_event = run.parser.synthetic_event(
                    "error",
                    stderr_text or fallback,
                    {
                        "state": run.state,
                        "exit_code": status.get("exit_code"),
                        "stderr": stderr_text or fallback,
                    },
                )
                run.error_summary = error_event.summary
                self.append_agent_event(run, error_event)
            elif run.state == "succeeded":
                self.append_agent_event(
                    run,
                    run.parser.synthetic_event(
                        "completed", f"{display_name} process exited successfully; task outcome is unverified"
                    ),
                )
            else:
                self.append_agent_event(
                    run,
                    run.parser.synthetic_event(
                        "status",
                        f"{display_name} run {run.state}",
                        {"state": run.state},
                    ),
                )
            run.terminal_event_emitted = True
        return status, terminal
