"""agy (Antigravity CLI): read-only or workspace-write runs with same-session continuation."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from tiancheng_mcp.agents import AgentProfileRegistry, parse_agent_profile_definitions
from tiancheng_mcp.agy_adapter import AgyJsonlParser, NO_TOOLS_SETTINGS, TC_ROOT
from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.policy import AccessPolicy
from tiancheng_mcp.service import TianChengService

CID = "87c290bd-1406-4f63-809d-6c7c38683b6f"
AGY = ["C:/agy/agy.exe"]


def _line(event, **body):
    return json.dumps({"event": event, event: body, **({"conversation_id": body["conversation_id"]}
                                                       if event == "init" else {})})


def _init(cid=CID):
    return json.dumps({"event": "init", "conversation_id": cid,
                       "init": {"cwd": "C:/w", "tools": ["run_command"], "permission_mode": "strict"}})


DENIED = "permission check failed for write_file \"C:/w/x\": Permission denied. Matches user-configured deny rule."


def _tool(name, state, message=None):
    info = {"output": "private canary", **({"error": {"type": "TOOL_ERROR", "message": message}} if message else {})}
    return _line("step_update", conversation_id=CID, step_index=2, step_type="tool",
                 tool_name=name, state=state, tool_info=info)


def _result(status="SUCCESS", response="AGY-OK\n", **extra):
    return _line("result", conversation_id=CID, status=status, response=response, **extra)


def test_read_only_run_denies_every_tool_category():
    registry = AgentProfileRegistry({"agy": AGY})
    profile = registry.get("agy-default")
    command = registry.build_command(profile, AGY, prompt="-x reply", cwd="C:/w", sandbox="read-only")
    assert command[:2] == [*AGY, "--print=-x reply"]
    settings = json.loads(command[command.index("--settings") + 1])
    assert settings["toolPermission"] == "strict" and settings["agentMode"] == ""
    assert {"command(*)", "unsandboxed(*)", "write_file(*)", "read_file(*)", "list_dir(*)",
            "read_url(*)", "execute_url(*)", "mcp(*)"} <= set(settings["permissions"]["deny"])
    assert "--model" not in command and "--conversation" not in command
    assert "--dangerously-skip-permissions" not in command and "--sandbox" not in command
    resumed = registry.build_command(profile, AGY, prompt="again", cwd="C:/w",
                                     sandbox="read-only", native_session_id=CID)
    assert resumed[-2:] == ["--conversation", CID]
    capabilities = next(p for p in registry.providers() if p["provider"] == "agy")["capabilities"]
    assert capabilities["resume"] is True and capabilities["attach"] is True
    with pytest.raises(ValueError, match="native_session_id"):
        registry.build_command(profile, AGY, prompt="x", cwd="C:/w", sandbox="read-only",
                               native_session_id="--dangerously-skip-permissions")
    with pytest.raises(ValueError, match="Unknown agy option fields"):
        registry.build_command(profile, AGY, prompt="x", cwd="C:/w", sandbox="read-only",
                               invocation_options={"config": "other"})


def test_workspace_write_run_uses_agy_sandbox_with_only_the_workspace_writable():
    registry = AgentProfileRegistry({"agy": AGY})
    profile = registry.get("agy-default")
    outside = Path(TC_ROOT.anchor)  # pytest's tmp_path lives under the tc checkout
    workspace = outside / "agy-write-test-ws"
    command = registry.build_command(profile, AGY, prompt="edit", cwd=str(workspace),
                                     sandbox="workspace-write")
    assert command[-1] == "--sandbox" and "--dangerously-skip-permissions" not in command
    settings = json.loads(command[command.index("--settings") + 1])
    assert settings["toolPermission"] == "proceed-in-sandbox"
    assert settings["agentMode"] == "accept-edits"  # never auto: it approves sandbox escapes itself
    assert settings["enableTerminalSandbox"] is True and settings["allowNonWorkspaceAccess"] is False
    assert settings["permissions"]["allow"] == [f"write_file({workspace.resolve().as_posix()})"]
    assert f"read_file({TC_ROOT.as_posix()})" in settings["permissions"]["deny"]
    assert {"read_url(*)", "execute_url(*)", "mcp(*)"} <= set(settings["permissions"]["deny"])
    for inside in (TC_ROOT, TC_ROOT / "state"):
        with pytest.raises(PermissionError, match="tiancheng-mcp"):
            registry.build_command(profile, AGY, prompt="x", cwd=str(inside), sandbox="workspace-write")
    with pytest.raises(ValueError, match="parentheses"):
        registry.build_command(profile, AGY, prompt="x", cwd=str(outside / "a(b)"),
                               sandbox="workspace-write")


def test_local_profile_picks_a_model_and_must_use_agy_sign_in():
    rows = [{"name": "agy-flash", "provider": "agy", "provider_profile": "gemini-3.8-flash-low",
             "auth": {"mode": "existing-login"}}]
    definitions = parse_agent_profile_definitions(
        {"version": 3, "inherit_defaults": True, "profiles": rows}).profiles
    registry = AgentProfileRegistry({"agy": AGY}, profile_definitions=definitions)
    command = registry.build_command(registry.get("agy-flash"), AGY, prompt="x", cwd="C:/w",
                                     sandbox="read-only")
    assert command[command.index("--model") + 1] == "gemini-3.8-flash-low"
    with pytest.raises(ValueError, match="existing-login"):
        parse_agent_profile_definitions({"version": 3, "inherit_defaults": True, "profiles": [
            {**rows[0], "auth": {"mode": "env", "credential_env": "AGY_KEY"}}]})
    bad = parse_agent_profile_definitions({"version": 3, "inherit_defaults": True, "profiles": [
        {**rows[0], "provider_profile": "x --dangerously-skip-permissions"}]}).profiles
    registry = AgentProfileRegistry({"agy": AGY}, profile_definitions=bad)
    with pytest.raises(ValueError, match="model"):
        registry.build_command(registry.get("agy-flash"), AGY, prompt="x", cwd="C:/w",
                               sandbox="read-only")


def test_parser_keeps_only_the_final_answer_and_tolerates_denied_tools():
    parser = AgyJsonlParser()
    assert parser.feed_line(_init()).type == "thread_started"
    assert parser.native_session_id == CID
    assert parser.feed_line(_tool("read_file", "ACTIVE")) is None
    denied = parser.feed_line(_tool("read_file", "ERROR", DENIED))
    assert denied.type == "status" and "canary" not in str(denied.as_dict())
    assert denied.summary == "agy permission denied: read_file"
    assert parser.feed_line(_tool("search_web", "DONE")) is None
    delta = _line("step_update", conversation_id=CID, step_type="agent_response",
                  state="ACTIVE", text_delta="private delta")
    assert all(parser.feed_line(delta) is None for _ in range(31))
    assert "private delta" not in str(parser.feed_line(delta).as_dict())
    final = parser.feed_line(_result())
    assert final.type == "agent_message" and final.data == {"text": "AGY-OK"}
    assert parser.done and not parser.policy_violation and not parser.reported_error


@pytest.mark.parametrize("tool", ["run_command", "write_to_file", "browser_click_element", "call_mcp_tool"])
def test_any_completed_local_tool_is_a_policy_violation(tool):
    parser = AgyJsonlParser()
    event = parser.feed_line(_tool(tool, "DONE"))
    assert event.type == "error" and parser.policy_violation


def test_write_mode_init_allows_file_and_command_tools_only():
    parser = AgyJsonlParser()
    init = json.loads(_init())
    init["init"]["permission_mode"] = "proceed-in-sandbox"
    parser.feed_line(json.dumps(init))
    for tool in ("read_file", "write_file", "list_dir"):
        assert parser.feed_line(_tool(tool, "DONE")) is None
    assert parser.feed_line(_tool("run_command", "DONE")).type == "command_completed"
    assert parser.feed_line(_tool("run_command", "ERROR", "exit code 1")) is None  # same step, once
    assert not parser.policy_violation
    for tool in ("browser_click_element", "call_mcp_tool", "schedule"):
        assert parser.feed_line(_tool(tool, "DONE")).type == "error"
    assert parser.policy_violation


def _command(step, state, command="echo hi", output=None, message=None):
    info = {"name": "run_command", "parameters": {"CommandLine": command}}
    if output is not None:
        info["output"] = output
    if message is not None:
        info["error"] = {"type": "TOOL_ERROR", "message": message}
    return _line("step_update", conversation_id=CID, step_index=step, step_type="tool",
                 tool_name="run_command", state=state, tool_info=info)


def test_write_mode_records_each_command_once_with_its_exit_code(monkeypatch):
    seen = []
    monkeypatch.setattr("tiancheng_mcp.agy_adapter.observe_parser_event",
                        lambda parser, event, raw: seen.append((event.type, raw["item"]["id"])))
    parser = AgyJsonlParser()
    parser.feed_line(_line("init", conversation_id=CID, permission_mode="proceed-in-sandbox"))
    started = parser.feed_line(_command(2, "ACTIVE", "echo hello-probe"))
    assert started.type == "command_started"
    assert started.data == {"tool": "run_command", "command": "echo hello-probe", "item_id": "step-2"}
    assert parser.feed_line(_command(2, "ACTIVE", "echo hello-probe")) is None
    done = parser.feed_line(_command(2, "DONE", "echo hello-probe",
                                     "Duration: 29s\nCommand exited with code 0.\n\nCommand output:\nsecret-out\r\n"))
    assert done.type == "command_completed"
    assert done.data == {"tool": "run_command", "status": "completed", "exit_code": 0, "item_id": "step-2"}
    assert "secret-out" not in json.dumps(done.as_dict())
    assert parser.feed_line(_command(2, "DONE", output="Command exited with code 0.")) is None
    parser.feed_line(_command(4, "ACTIVE", "cmd /c exit 3"))
    failed = parser.feed_line(_command(4, "DONE", "cmd /c exit 3",
                                       "Duration: 26s\nCommand exited with code 1.\n\nNo output from the command."))
    assert failed.data["exit_code"] == 1 and failed.data["status"] == "completed"
    parser.feed_line(_command(6, "ACTIVE", "rm -rf /"))
    denied = parser.feed_line(_command(6, "ERROR", "rm -rf /", message=DENIED))
    assert denied.type == "command_completed" and parser.permission_denied
    assert denied.data["status"] == "failed" and denied.data["reason"] == "denied"
    assert parser.feed_line(_command(7, "ERROR", message="timed out")).data["status"] == "failed"
    assert not parser.policy_violation
    assert [kind for kind, _ in seen] == ["command_started", "command_completed"] * 3 + ["command_completed"]
    assert {item for _, item in seen} == {"step-2", "step-4", "step-6", "step-7"}


def test_read_only_mode_records_no_commands():
    parser = AgyJsonlParser()
    assert parser.feed_line(_command(2, "ACTIVE")) is None
    assert parser.feed_line(_command(2, "DONE", output="Command exited with code 0.")).type == "error"
    assert parser.policy_violation


def test_write_mode_reports_denied_write_and_missing_response():
    parser = AgyJsonlParser()
    parser.feed_line(_line("init", conversation_id=CID, permission_mode="proceed-in-sandbox"))
    denied = parser.feed_line(_tool("write_file", "ERROR", DENIED))
    assert denied.type == "status"
    assert denied.summary == "agy permission denied: write_file"
    assert "C:/w/x" not in str(denied.as_dict()) and "canary" not in str(denied.as_dict())
    assert not parser.policy_violation and not parser.reported_error

    result = parser.feed_line(_result(response=None))
    assert result.type == "error"
    assert result.summary == "agy permission denied the request and produced no response"
    assert parser.done and parser.reported_error and parser.final_message is None
    assert not parser.policy_violation


def test_denied_tool_event_omits_unrecognized_tool_name():
    parser = AgyJsonlParser()
    denied = parser.feed_line(_tool("mcp(C:/w/x)", "ERROR", DENIED))
    assert denied.type == "status"
    assert denied.summary == "agy permission denied: unknown tool"
    assert "C:/w/x" not in str(denied.as_dict())


@pytest.mark.parametrize("message", [None, "command exited with code 1 after writing out.txt"])
def test_a_tool_error_that_is_not_a_permission_denial_is_a_policy_violation(message):
    parser = AgyJsonlParser()
    event = parser.feed_line(_tool("run_command", "ERROR", message))
    assert event.type == "error" and parser.policy_violation
    assert parser.feed_line(_tool("search_web", "ERROR", "network")) is None


@pytest.mark.parametrize("reason", ["print_timeout", "interrupted", "error"])
def test_success_with_an_early_finish_reason_is_not_a_complete_answer(reason):
    parser = AgyJsonlParser()
    event = parser.feed_line(_result(finished_reason=reason))
    assert event.type == "error" and reason in event.summary
    assert parser.reported_error and parser.final_message is None


@pytest.mark.parametrize("response", [None, "", "  \n"])
def test_success_without_a_response_reports_empty_response(response):
    parser = AgyJsonlParser()
    event = parser.feed_line(_result(response=response))
    assert event.type == "error"
    assert event.summary == "agy run ended without a response (empty response)"
    assert parser.done and parser.reported_error and parser.final_message is None


def test_error_timeout_and_oversized_lines_fail_closed():
    timeout = AgyJsonlParser()
    event = timeout.feed_line(_result("ERROR", "", error="print timeout", finished_reason="print_timeout"))
    assert event.type == "error" and "print_timeout" in event.summary
    assert timeout.reported_error and timeout.final_message is None
    big = AgyJsonlParser()
    assert big.feed_line("x" * (256 * 1024 + 1)).type == "error" and big.policy_violation
    assert AgyJsonlParser.strict_protocol is True and AgyJsonlParser.keeps_native_session_id is True
    assert "toolPermission" in NO_TOOLS_SETTINGS


_FAKE_AGY = r"""
import json, pathlib, sys
args = sys.argv[1:]
if args == ['acp']:
    forks = pathlib.Path(__file__).with_name('agy-forks.json')
    known = json.loads(forks.read_text()) if forks.exists() else {}
    for line in sys.stdin:
        request = json.loads(line)
        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {}}), flush=True)
        if request['method'] == 'initialize':
            reply = {'result': {'protocolVersion': 1}}
        elif request['params']['sessionId'] == 'conv-missing':
            reply = {'error': {'code': -32002, 'message': 'Session not found: conv-missing'}}
        else:
            new = 'conv-fork-%d' % (len(known) + 1)
            known[new] = request['params']['sessionId']
            forks.write_text(json.dumps(known))
            reply = {'result': {'sessionId': new}}
        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], **reply}), flush=True)
    sys.exit(0)
assert args[0].startswith('--print=') and '--settings' in args
assert json.loads(args[args.index('--settings') + 1])['toolPermission'] == 'strict'
state = pathlib.Path(__file__).with_name('agy-state.json')
plan = json.loads(state.read_text()) if state.exists() else {}
cid = args[args.index('--conversation') + 1] if '--conversation' in args else 'conv-first'
cid = plan.get('force_cid', cid)
emit = lambda e, body: print(json.dumps({'event': e, e: body, **({'conversation_id': cid} if e == 'init' else {})}), flush=True)
emit('init', {'cwd': '.', 'tools': [], 'permission_mode': 'strict'})
emit('step_update', {'conversation_id': cid, 'step_type': 'tool', 'tool_name': plan.get('tool', 'read_file'), 'state': plan.get('tool_state', 'ERROR'), 'tool_info': {'error': {'message': 'permission check failed for read_file'}}})
emit('result', {'conversation_id': cid, 'status': 'SUCCESS', 'response': 'AGY:' + cid})
"""


def _service(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "fake_agy.py"
    script.write_text(_FAKE_AGY, encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_agent_only_commands",
                        lambda self: {"agy": [sys.executable, str(script)]})
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(), enable_agent_catalog=False,
    )
    return service, tmp_path / "agy-state.json"


def _finish(service, session_id, run_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        inspected = service.agent_run_inspect(session_id, run_id)
        if inspected["state"] not in {"queued", "running"}:
            return inspected
        time.sleep(0.05)
    raise AssertionError("agy run did not finish")


def test_fake_agy_forks_through_acp_and_runs_the_copy(monkeypatch, tmp_path):
    service, state = _service(monkeypatch, tmp_path)
    try:
        session = service.agent_session_create(profile="agy-default", sandbox="read-only")
        sid = session["session_id"]
        with pytest.raises(ValueError, match="bound native session"):
            service.agent_run_start(sid, "fork nothing", run_action="fork")
        first = service.agent_run_start(sid, "remember")
        assert _finish(service, sid, first["run_id"])["state"] == "succeeded"
        fork = service.agent_run_start(sid, "branch", run_action="fork")
        assert _finish(service, sid, fork["run_id"])["state"] == "succeeded"
        assert service.agent_run_result(sid, fork["run_id"])["result"] == "AGY:conv-fork-1"
        assert json.loads((tmp_path / "agy-forks.json").read_text()) == {"conv-fork-1": "conv-first"}
        again = service.agent_run_start(sid, "continue the branch")
        assert _finish(service, sid, again["run_id"])["state"] == "succeeded"
        assert service.agent_run_result(sid, again["run_id"])["result"] == "AGY:conv-fork-1"

        state.write_text(json.dumps({"force_cid": "conv-silently-new"}))
        wrong = service.agent_run_start(sid, "branch again", run_action="fork")
        assert _finish(service, sid, wrong["run_id"])["state"] == "failed"
    finally:
        service.shutdown()


def test_acp_fork_reports_a_missing_conversation(tmp_path):
    from tiancheng_mcp.agy_fork import acp_fork
    script = tmp_path / "fake_agy.py"
    script.write_text(_FAKE_AGY, encoding="utf-8")
    with pytest.raises(ValueError, match="no conversation"):
        acp_fork([sys.executable, str(script)], "conv-missing", cwd=str(tmp_path), environment=None)
    assert acp_fork([sys.executable, str(script)], "conv-a", cwd=str(tmp_path), environment=None) == "conv-fork-1"


def test_fake_agy_continues_the_same_conversation_through_the_service(monkeypatch, tmp_path):
    service, state = _service(monkeypatch, tmp_path)
    try:
        session = service.agent_session_create(profile="agy-default", sandbox="read-only")
        sid = session["session_id"]
        first = service.agent_run_start(sid, "remember")
        assert _finish(service, sid, first["run_id"])["state"] == "succeeded"
        assert service.agent_run_result(sid, first["run_id"])["result"] == "AGY:conv-first"
        second = service.agent_run_start(sid, "recall")
        assert _finish(service, sid, second["run_id"])["state"] == "succeeded"
        assert service.agent_run_result(sid, second["run_id"])["result"] == "AGY:conv-first"

        state.write_text(json.dumps({"force_cid": "conv-silently-new"}))
        third = service.agent_run_start(sid, "recall again")
        failed = _finish(service, sid, third["run_id"])
        assert failed["state"] == "failed"
        assert "different native session id" in service._get_agent_run(sid, third["run_id"])[1].error_summary

        state.write_text(json.dumps({"tool": "run_command", "tool_state": "DONE"}))
        other = service.agent_session_create(profile="agy-default", sandbox="read-only")
        run = service.agent_run_start(other["session_id"], "try a tool")
        violated = _finish(service, other["session_id"], run["run_id"])
        assert violated["state"] == "failed"
        assert "forbidden tool" in service._get_agent_run(other["session_id"], run["run_id"])[1].error_summary
    finally:
        service.shutdown()
