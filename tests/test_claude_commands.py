"""Claude trusted-shell command audit events (shapes from Claude 2.1.321)."""

from __future__ import annotations

import json

from tiancheng_mcp.agents import AgentRunState
from tiancheng_mcp.agent_run_refresh import AgentRunRefresher
from tiancheng_mcp.claude_adapter import ClaudeJsonlParser


def _call(item_id: str, command: str, tool: str = "PowerShell") -> str:
    return json.dumps({"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": item_id, "name": tool,
        "input": {"command": command, "description": "x"}}]}})


def _result(item_id: str, content, is_error: bool, detail=None) -> str:
    raw = {"type": "user", "message": {"content": [{
        "type": "tool_result", "tool_use_id": item_id, "content": content, "is_error": is_error}]}}
    if detail is not None:
        raw["tool_use_result"] = detail
    return json.dumps(raw)


def test_each_shell_call_becomes_started_and_completed_events() -> None:
    parser = ClaudeJsonlParser()
    started = parser.feed_line(_call("toolu_ok", "echo hello-audit"))
    assert started.type == "command_started"
    assert started.data == {"tool": "PowerShell", "command": "echo hello-audit", "item_id": "toolu_ok"}
    done = parser.feed_line(_result("toolu_ok", "hello-audit", False,
                                    {"stdout": "hello-audit", "interrupted": False}))
    assert done.type == "command_completed"
    assert done.data == {"tool": "PowerShell", "status": "completed", "exit_code": 0, "item_id": "toolu_ok"}
    assert "hello-audit" not in done.summary  # output is never kept

    parser.feed_line(_call("toolu_bad", "ls nope", tool="Bash"))
    failed = parser.feed_line(_result("toolu_bad", "Exit code 2\nls: nope: No such file", True))
    assert failed.data == {"tool": "Bash", "status": "failed", "exit_code": 2, "item_id": "toolu_bad"}

    parser.feed_line(_call("toolu_denied", "rm -rf x"))
    denied = parser.feed_line(_result("toolu_denied", [{"type": "text", "text": "Permission denied"}], True))
    assert (denied.data["status"], denied.data["exit_code"]) == ("failed", None)

    parser.feed_line(_call("toolu_stop", "sleep 99"))
    stopped = parser.feed_line(_result("toolu_stop", "", False, {"interrupted": True}))
    assert (stopped.data["status"], stopped.data["exit_code"]) == ("unknown", None)


def test_command_text_is_redacted_and_bounded_and_other_tools_ignored() -> None:
    parser = ClaudeJsonlParser()
    secret = parser.feed_line(_call("toolu_s", "curl -H 'Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz123456' x"))
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in json.dumps(secret.as_dict())
    long = parser.feed_line(_call("toolu_l", "echo " + "a" * 10000))
    assert long.truncated and len(long.data["command"].encode()) <= 4096
    assert parser.feed_line(json.dumps({"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": "toolu_r", "name": "Read", "input": {"file_path": "x"}}]}})) is None
    # A result for an unknown call is not a command.
    assert parser.feed_line(_result("toolu_r", "text", False)).type == "status"


def test_command_events_feed_run_outcomes() -> None:
    parser = ClaudeJsonlParser()
    run = AgentRunState.__new__(AgentRunState)
    run.__dict__.update(commands_observed=0, command_failures=0, commands_unknown=0,
                        provider_errors_observed=0, events=[], lock=__import__("threading").Lock())
    for line in (_call("a", "echo 1"), _result("a", "1", False),
                 _call("b", "exit 3"), _result("b", "Exit code 3", True)):
        AgentRunRefresher.append_agent_event(run, parser.feed_line(line))
    assert (run.commands_observed, run.command_failures, run.commands_unknown) == (2, 1, 0)
