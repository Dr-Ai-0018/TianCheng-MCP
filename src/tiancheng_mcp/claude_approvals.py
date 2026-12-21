"""Claude Code's own permission prompts, answered by the caller.

With ``--permission-prompt-tool stdio`` and stream-json input, Claude sends a
``control_request`` {subtype: "can_use_tool", tool_name, input, description,
tool_use_id} on stdout before each tool use its permission rules do not
already allow, and waits for a ``control_response`` on stdin: ``allow`` (with
the input to use) or ``deny`` (with a message; ``interrupt`` also stops the
turn). The prompt itself goes in as the first ``user`` message. Claude 2.1.321.

The shared approval runtime drives this object like Codex's app-server
channel: requests become ``agent_approval`` entries, decisions go back on
stdin, and stdin closes once Claude reports its result.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .agent_adapters import MAX_AGENT_PROMPT_CHARS, ApprovalChannel, redact_text
from .claude_adapter import ClaudeJsonlParser

MAX_APPROVAL_BYTES = 16_384
MAX_LINE_BYTES = 1024 * 1024
APPROVAL_TTL_SECONDS = 300
INIT_ID = "tc_initialize"
DECISIONS = ("accept", "decline", "cancel")


def _respond(request_id: str, response: dict[str, Any]) -> dict[str, Any]:
    return {"type": "control_response",
            "response": {"subtype": "success", "request_id": request_id, "response": response}}


class ClaudeApprovalParser(ClaudeJsonlParser, ApprovalChannel):
    def __init__(self, prompt: str) -> None:
        super().__init__()
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_AGENT_PROMPT_CHARS:
            raise ValueError("prompt must be non-empty text within the agent prompt limit")
        self.pending: dict[str, dict[str, Any]] = {}
        self.seen_requests: set[str] = set()
        self.done: str | None = None
        self.failure_message: str | None = None
        self.stdin_closed = False
        self.approval_observer = None
        self.observation_delivery: dict[str, tuple[str, str]] = {}
        self.outgoing: list[dict[str, Any]] = [
            {"type": "control_request", "request_id": INIT_ID, "request": {"subtype": "initialize"}},
            {"type": "user", "message": {"role": "user", "content": prompt}},
        ]

    @staticmethod
    def delivery_key(message: dict[str, Any]) -> str:
        response = message.get("response") if isinstance(message.get("response"), dict) else {}
        return json.dumps(response.get("request_id"))

    def fail(self, message: str):
        self.done = "failed"
        self.failure_message = redact_text(message)[0]
        self._withdraw_observation()
        self.pending.clear()
        return self.synthetic_event("error", message)

    def _observe_approval(self, phase: str, approval_id: str, metadata: dict) -> None:
        if self.approval_observer is not None:
            try:
                self.approval_observer(phase, approval_id, metadata)
            except Exception:
                pass

    def _withdraw_observation(self) -> None:
        for key in self.pending:
            self._observe_approval("withdrawn", key, {})

    def observation_delivery_failed(self) -> None:
        for approval_id, decision in self.observation_delivery.values():
            self._observe_approval("response_failed", approval_id, {"decision": decision})
        self.observation_delivery.clear()

    def _reply(self, request: dict[str, Any], decision: str, approval_id: str | None = None) -> None:
        if decision == "accept":
            answer = {"behavior": "allow", "updatedInput": request["input"]}
        else:
            answer = {"behavior": "deny", "message": "The user declined this tool use."}
            if decision == "cancel":
                answer.update(message="The user cancelled this turn.", interrupt=True)
        self.outgoing.append(_respond(request["request_id"], answer))
        if approval_id is not None and self.approval_observer is not None:
            self.observation_delivery[json.dumps(request["request_id"])] = (approval_id, decision)

    def expire(self) -> None:
        for key, request in list(self.pending.items()):
            if time.monotonic() >= request["deadline"]:
                self._reply(request, "cancel", key)
                self._observe_approval("expired", key, {"decision": "cancel"})
                del self.pending[key]

    def list_pending(self) -> list[dict[str, Any]]:
        self.expire()
        return [dict(r["public"]) for r in self.pending.values()]

    def respond(self, approval_id: str, decision: str) -> dict[str, Any]:
        self.expire()
        if decision not in DECISIONS:
            raise ValueError("decision must be accept, decline, or cancel")
        if self.done or approval_id not in self.pending:
            raise FileNotFoundError("Approval expired, resolved, or not in this run")
        request = self.pending.pop(approval_id)
        self._reply(request, decision, approval_id)
        self._observe_approval("decision_submitted", approval_id, {"decision": decision})
        return {"approval_id": approval_id, "decision": decision, "status": "submitted"}

    def feed_line(self, line: str):
        if not isinstance(line, str) or not line.strip():
            return None
        if len(line.encode()) > MAX_LINE_BYTES:
            return self.fail("Claude control message exceeds protocol limit")
        try:
            message = json.loads(line)
        except ValueError:
            return None
        if not isinstance(message, dict):
            return None
        kind = message.get("type")
        if kind == "control_request":
            return None if self.done else self._request(message)
        if kind == "control_response":
            response = message.get("response") if isinstance(message.get("response"), dict) else {}
            if response.get("request_id") == INIT_ID and response.get("subtype") == "error":
                return self.fail("Claude refused the control protocol")
            return None
        if kind == "control_cancel_request":
            for key, request in list(self.pending.items()):
                if request["request_id"] == message.get("request_id"):
                    self._observe_approval("withdrawn", key, {})
                    del self.pending[key]
            return None
        event = super().feed_line(line)
        if kind == "result" and not self.done:
            self.done = "failed" if message.get("is_error") else "succeeded"
            if self.done == "failed":
                self.failure_message = event.summary if event is not None else "Claude reported an error"
            self._withdraw_observation()
            self.pending.clear()
        return event

    def _request(self, message: dict[str, Any]):
        request_id, body = message.get("request_id"), message.get("request")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 128 or not isinstance(body, dict):
            return self.fail("Invalid Claude control request")
        if request_id in self.seen_requests or len(self.seen_requests) >= 256:
            return self.fail("Duplicate or excessive Claude control requests")
        self.seen_requests.add(request_id)
        if body.get("subtype") != "can_use_tool":
            self.outgoing.append({"type": "control_response", "response": {
                "subtype": "error", "request_id": request_id, "error": "Unsupported control request"}})
            return self.synthetic_event("status", "Unsupported Claude control request rejected")
        tool, tool_input = body.get("tool_name"), body.get("input")
        request = {"request_id": request_id, "input": tool_input}
        if len(self.pending) >= 16:
            self._reply(request, "cancel")
            return self.synthetic_event("status", "Approval capacity reached; cancelled")
        details = {"tool_name": tool, "input": tool_input, "description": body.get("description"),
                   "tool_use_id": body.get("tool_use_id")}
        encoded = json.dumps(details, ensure_ascii=False)
        safe, clipped = redact_text(encoded, MAX_APPROVAL_BYTES)
        if (not isinstance(tool, str) or not isinstance(tool_input, dict) or clipped
                or safe != encoded or "�" in encoded):
            self._reply(request, "cancel")
            return self.synthetic_event("status", "Approval details unavailable or unsafe to display; cancelled")
        approval_id = "approval_" + uuid.uuid4().hex
        public = {"approval_id": approval_id, "method": "can_use_tool", "thread_id": self.native_session_id,
                  "item_id": body.get("tool_use_id"), "details": details,
                  "allowed_decisions": list(DECISIONS), "expires_at_epoch": time.time() + APPROVAL_TTL_SECONDS}
        self.pending[approval_id] = {**request, "deadline": time.monotonic() + APPROVAL_TTL_SECONDS,
                                     "public": public}
        self._observe_approval("received", approval_id, {"native_item_id": body.get("tool_use_id")})
        return self.synthetic_event("approval_requested", "User decision required", {"approval_id": approval_id})
