"""Claude Code manual approval: Claude's own permission prompts go to the caller."""

from __future__ import annotations

import json
import sys
import time

import pytest

from tiancheng_mcp.agents import AgentProfileRegistry
from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.claude_adapter import RUN_OPTIONS
from tiancheng_mcp.claude_approvals import ClaudeApprovalParser
from tiancheng_mcp.policy import AccessPolicy
from tiancheng_mcp.service import TianChengService

CLAUDE = ["C:/claude/claude.exe"]


def _ask(request_id="req-1", tool="Write", **tool_input):
    return json.dumps({"type": "control_request", "request_id": request_id, "request": {
        "subtype": "can_use_tool", "tool_name": tool, "display_name": tool,
        "input": tool_input or {"file_path": "C:/w/a.txt", "content": "HELLO"},
        "description": "a.txt", "tool_use_id": "toolu_1"}})


def test_manual_option_is_claude_only_workspace_write_and_switches_the_transport():
    assert RUN_OPTIONS.normalize({"manual_approval": True, "model": "haiku"}) == {
        "manual_approval": True, "model": "haiku"}
    assert RUN_OPTIONS.normalize({"manual_approval": None}, allow_null=True) == {"manual_approval": None}
    with pytest.raises(ValueError, match="true or false"):
        RUN_OPTIONS.normalize({"manual_approval": "yes"})
    assert RUN_OPTIONS.arguments({"manual_approval": True, "model": "haiku"}) == ["--model", "haiku"]
    registry = AgentProfileRegistry({"claude": CLAUDE})
    profile = registry.get("claude-default")
    with pytest.raises(ValueError, match="workspace-write"):
        RUN_OPTIONS.manual_launch(CLAUDE, prompt="x", cwd="C:/w", sandbox="read-only", profile=profile,
                                  options={"manual_approval": True}, native_id=None, runtime_home=None,
                                  environment={}, action="continue")
    parser, command = RUN_OPTIONS.manual_launch(
        CLAUDE, prompt="-x do it", cwd="C:/w", sandbox="workspace-write", profile=profile,
        options={"manual_approval": True}, native_id="claude_base_1", runtime_home=None,
        environment={}, action="fork")
    assert isinstance(parser, ClaudeApprovalParser)
    assert "-x do it" not in command
    assert command[command.index("--permission-mode") + 1] == "default"
    assert command[command.index("--input-format") + 1] == "stream-json"
    assert command[command.index("--permission-prompt-tool") + 1] == "stdio"
    assert command[-3:] == ["--resume", "claude_base_1", "--fork-session"]
    assert parser.outgoing[1] == {"type": "user", "message": {"role": "user", "content": "-x do it"}}


def test_requests_become_approvals_and_decisions_go_back_on_stdin():
    parser = ClaudeApprovalParser("write a file")
    parser.outgoing.clear()
    event = parser.feed_line(_ask())
    assert event.type == "approval_requested"
    [pending] = parser.list_pending()
    assert pending["details"]["tool_name"] == "Write" and pending["allowed_decisions"] == ["accept", "decline", "cancel"]
    parser.respond(pending["approval_id"], "accept")
    assert parser.outgoing.pop() == {"type": "control_response", "response": {
        "subtype": "success", "request_id": "req-1",
        "response": {"behavior": "allow", "updatedInput": {"file_path": "C:/w/a.txt", "content": "HELLO"}}}}
    with pytest.raises(FileNotFoundError):
        parser.respond(pending["approval_id"], "accept")

    parser.feed_line(_ask("req-2", "PowerShell", command="Remove-Item x"))
    parser.respond(parser.list_pending()[0]["approval_id"], "decline")
    assert parser.outgoing.pop()["response"]["response"]["behavior"] == "deny"
    parser.feed_line(_ask("req-3", "PowerShell", command="Remove-Item y"))
    parser.respond(parser.list_pending()[0]["approval_id"], "cancel")
    assert parser.outgoing.pop()["response"]["response"]["interrupt"] is True
    assert parser.feed_line(_ask("req-3")).type == "error" and parser.done == "failed"  # replayed id


def test_unsafe_unknown_and_expired_requests_are_never_left_open(monkeypatch):
    parser = ClaudeApprovalParser("x")
    parser.outgoing.clear()
    assert "unsafe" in parser.feed_line(_ask("big", content="x" * 20_000, file_path="a")).summary
    assert parser.outgoing.pop()["response"]["response"]["behavior"] == "deny"
    hook = json.dumps({"type": "control_request", "request_id": "h1", "request": {"subtype": "hook_callback"}})
    assert parser.feed_line(hook).type == "status"
    assert parser.outgoing.pop()["response"]["subtype"] == "error"
    parser.feed_line(_ask("late"))
    now = time.monotonic()
    monkeypatch.setattr("tiancheng_mcp.claude_approvals.time.monotonic", lambda: now + 301)
    assert parser.list_pending() == []
    assert parser.outgoing.pop()["response"]["response"]["interrupt"] is True


def test_result_ends_the_channel_and_keeps_the_answer():
    parser = ClaudeApprovalParser("x")
    parser.feed_line(json.dumps({"type": "system", "subtype": "init", "session_id": "claude_base_1"}))
    parser.feed_line(_ask())
    assert parser.feed_line(json.dumps({"type": "result", "result": "DONE", "is_error": False})).type == "agent_message"
    assert parser.done == "succeeded" and parser.pending == {} and parser.final_message == "DONE"
    assert parser.native_session_id == "claude_base_1"


_FAKE_CLAUDE = r"""
import json, pathlib, sys
args = sys.argv[1:]
assert '--permission-prompt-tool' in args and args[args.index('--permission-mode') + 1] == 'default'
emit = lambda obj: print(json.dumps(obj), flush=True)
lines = iter(sys.stdin)
init = json.loads(next(lines))
emit({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': init['request_id'], 'response': {}}})
prompt = json.loads(next(lines))['message']['content']
emit({'type': 'system', 'subtype': 'init', 'session_id': 'claude_fake_1', 'model': 'haiku'})
emit({'type': 'control_request', 'request_id': 'r1', 'request': {'subtype': 'can_use_tool', 'tool_name': 'Write',
      'input': {'file_path': 'a.txt', 'content': prompt}, 'tool_use_id': 'toolu_1'}})
answer = json.loads(next(lines))['response']['response']
if answer['behavior'] == 'allow':
    pathlib.Path('a.txt').write_text(answer['updatedInput']['content'])
emit({'type': 'result', 'result': 'WROTE' if answer['behavior'] == 'allow' else 'DENIED', 'is_error': False})
for _ in lines:
    pass
"""


def test_fake_claude_waits_for_the_caller_through_the_service(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE, encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_agent_only_commands",
                        lambda self: {"claude": [sys.executable, str(script)]})
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True,
                              access_policy=AccessPolicy.default(workspace),
                              agent_source_policy=AgentSourcePolicy.empty(), enable_agent_catalog=False)
    try:
        session = service.agent_session_create(profile="claude-default", sandbox="workspace-write",
                                                options={"manual_approval": True})
        sid = session["session_id"]
        for decision, expected in (("accept", "WROTE"), ("decline", "DENIED")):
            run = service.agent_run_start(sid, f"HELLO-{decision}")["run_id"]
            deadline = time.monotonic() + 15
            while not (pending := service.agent_approval_list(sid, run)["requests"]):
                assert time.monotonic() < deadline, "no approval request arrived"
                time.sleep(0.05)
            assert pending[0]["details"]["input"]["content"] == f"HELLO-{decision}"
            service.agent_approval_respond(sid, run, pending[0]["approval_id"], decision)
            while (state := service.agent_run_inspect(sid, run))["state"] in {"queued", "running"}:
                assert time.monotonic() < deadline, "run did not finish"
                time.sleep(0.05)
            assert state["state"] == "succeeded"
            assert service.agent_run_result(sid, run)["result"] == expected
        assert (workspace / "a.txt").read_text() == "HELLO-accept"
    finally:
        service.shutdown()
