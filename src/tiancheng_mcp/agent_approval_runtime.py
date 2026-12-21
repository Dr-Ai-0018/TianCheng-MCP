"""Agent manual approval transport and responses."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import Any

from .agent_adapters import ApprovalChannel
from .agents import AgentRunState

@dataclass(frozen=True)
class AgentApprovalsDependencies:
    agent_working_directory: Callable[..., Any]
    append_agent_event: Callable[..., Any]
    get_agent_run: Callable[..., Any]
    reauthorize_attached_session: Callable[..., Any]
    refresh_agent_run: Callable[..., Any]
    processes: Any


class AgentApprovals:
    def __init__(self, dependencies: AgentApprovalsDependencies):
        self.dependencies = dependencies

    def flush_manual_protocol(self, run: AgentRunState) -> None:
        parser = run.parser
        if not isinstance(parser, ApprovalChannel) or parser.stdin_closed:
            return
        process = self.dependencies.processes.get(run.process_id)
        parser.expire()
        if parser.done != "failed":
            while parser.outgoing:
                message = parser.outgoing.pop(0)
                key = parser.delivery_key(message) if hasattr(parser, 'delivery_key') else json.dumps(message.get('id'))
                delivery = parser.observation_delivery.pop(key, None)
                try:
                    process.send_input(json.dumps(message, ensure_ascii=False) + "\n")
                except (RuntimeError, OSError):
                    if delivery is not None:
                        parser._observe_approval('response_failed', delivery[0], {'decision': delivery[1]})
                    raise
                if delivery is not None:
                    parser._observe_approval('response_delivered', delivery[0], {'decision': delivery[1]})
        if parser.done:
            parser.stdin_closed = True
            process.send_input("", close_stdin=True)

    def agent_approval_list(self, session_id: str, run_id: str) -> dict[str, Any]:
        session, run = self.dependencies.get_agent_run(session_id, run_id)
        with session.lock, run.lock:
            self.dependencies.refresh_agent_run(session, run)
            requests = run.parser.list_pending() if isinstance(run.parser, ApprovalChannel) else []
            if run.state in {"queued", "running"}:
                self.flush_manual_protocol(run)
            return {"session_id": session_id, "run_id": run_id, "state": run.state,
                    "requests": requests, "count": len(requests)}

    def agent_approval_respond(self, session_id: str, run_id: str,
                               approval_id: str, decision: str) -> dict[str, Any]:
        session, run = self.dependencies.get_agent_run(session_id, run_id)
        with session.lock, run.lock:
            self.dependencies.refresh_agent_run(session, run)
            if session.closed or run.state not in {"queued", "running"}:
                raise PermissionError("Approval run is no longer active")
            if not isinstance(run.parser, ApprovalChannel):
                raise ValueError("Run is not using manual approval")
            # A workspace grant revoked while approval was pending must not be
            # resurrected by responding to the request.
            self.dependencies.agent_working_directory(session)
            if session.conversation_ref is not None:
                self.dependencies.reauthorize_attached_session(session)
            reply = run.parser.respond(approval_id, decision)
            try:
                self.flush_manual_protocol(run)
            except (RuntimeError, OSError):
                run.parser.fail("Approval response delivery failed")
                self.dependencies.processes.stop(run.process_id, force=True)
                raise RuntimeError("Approval response could not be delivered") from None
            self.dependencies.append_agent_event(run, run.parser.synthetic_event(
                "approval_responded", "Approval decision submitted",
                {"approval_id": approval_id, "decision": decision},
            ))
            return {"session_id": session_id, "run_id": run_id, **reply}
