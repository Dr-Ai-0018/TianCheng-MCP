"""Pi's opt-in, tool-free Agent runtime contract."""

from __future__ import annotations

import json
import sys
import time

import pytest

from tiancheng_mcp.agents import AgentProfileRegistry, load_agent_profile_definitions
from tiancheng_mcp.pi_adapter import PiJsonlParser
from tiancheng_mcp.pi_options import RULES as PI_OPTIONS
from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.policy import AccessPolicy
from tiancheng_mcp.service import TianChengService


PI_ID = "019abcde-1234-7abc-8def-0123456789ab"
OTHER_PI_ID = "019abcde-1234-7abc-8def-ba9876543210"


def _profile_file(tmp_path, *, model="example-model"):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({
        "version": 3,
        "inherit_defaults": True,
        "profiles": [{
            "name": "pi-qwen",
            "provider": "pi",
            "pi": {"provider": "example-provider", "model": model},
            "auth": {"mode": "env", "credential_env": "EXAMPLE_PI_KEY"},
        }],
    }), encoding="utf-8")
    return path


def test_pi_profile_is_server_owned_and_maps_sandbox_to_tools(tmp_path):
    definitions = load_agent_profile_definitions(_profile_file(tmp_path)).profiles
    registry = AgentProfileRegistry({"pi": ["node", "C:/pi/cli.js"]},
                                    profile_definitions=definitions)
    profile = registry.get("pi-qwen")
    command = registry.build_command(
        profile, ["node", "C:/pi/cli.js"], prompt="say hello",
        cwd="C:/workspace", sandbox="read-only",
    )
    assert command[:6] == [
        "node", "C:/pi/cli.js", "--provider", "example-provider",
        "--model", "example-model",
    ]
    assert "--no-tools" in command
    assert "--no-context-files" in command
    assert "--no-extensions" in command
    assert "--no-session" not in command and "--session" not in command
    assert "EXAMPLE_PI_KEY" not in command
    assert registry.providers()[0]["capabilities"]["resume"] is True
    writable = registry.build_command(profile, ["node", "C:/pi/cli.js"],
                                      prompt="x", cwd="C:/workspace",
                                      sandbox="workspace-write")
    # Pi's own default tools; Pi itself decides what they may touch.
    assert "--no-tools" not in writable and "--tools" not in writable
    assert "--no-extensions" in writable and "--no-context-files" in writable
    with pytest.raises(ValueError, match="sandbox"):
        registry.build_command(profile, ["node", "C:/pi/cli.js"],
                               prompt="x", cwd="C:/workspace",
                               sandbox="danger-full-access")
    resumed = registry.build_command(profile, ["node", "C:/pi/cli.js"],
                                     prompt="x", cwd="C:/workspace",
                                     sandbox="read-only", native_session_id=PI_ID)
    assert resumed[-2:] == ["--session", PI_ID]
    assert "--session-id" not in resumed
    for bad in ("other", PI_ID[:8], "--session", PI_ID.upper()):
        with pytest.raises(ValueError, match="native_session_id"):
            registry.build_command(profile, ["node", "C:/pi/cli.js"],
                                   prompt="x", cwd="C:/workspace",
                                   sandbox="read-only", native_session_id=bad)


def _routing(registry, profile, options):
    command = registry.build_command(profile, ["node", "C:/pi/cli.js"], prompt="x",
                                     cwd="C:/workspace", sandbox="read-only",
                                     invocation_options=options)
    return command[2:command.index("--mode")]


def test_pi_run_options_map_to_native_model_and_thinking(tmp_path):
    definitions = load_agent_profile_definitions(_profile_file(tmp_path)).profiles
    registry = AgentProfileRegistry({"pi": ["node", "C:/pi/cli.js"]},
                                    profile_definitions=definitions)
    profile = registry.get("pi-qwen")
    assert _routing(registry, profile, None) == [
        "--provider", "example-provider", "--model", "example-model"]
    assert _routing(registry, profile, {"reasoning_effort": "low"}) == [
        "--provider", "example-provider", "--model", "example-model", "--thinking", "low"]
    # A bare id keeps the profile provider.
    assert _routing(registry, profile, {"model": "other-model"}) == [
        "--provider", "example-provider", "--model", "other-model"]
    # provider/id goes to Pi alone; --provider would turn it into a custom id.
    assert _routing(registry, profile, {"model": "bnuapi/qwen4-35b-a3b",
                                        "reasoning_effort": "max"}) == [
        "--model", "bnuapi/qwen4-35b-a3b", "--thinking", "max"]
    assert _routing(registry, profile, {"model_provider": "bnuapi",
                                        "model": "Qwen/Qwen3.8-27B-FP8"}) == [
        "--provider", "bnuapi", "--model", "Qwen/Qwen3.8-27B-FP8"]
    assert _routing(registry, profile, {"model_provider": "bnuapi"}) == [
        "--provider", "bnuapi", "--model", "example-model"]


@pytest.mark.parametrize("options, error", [
    ({"reasoning_effort": "ultra"}, "reasoning_effort for Pi"),
    ({"model": "--api-key"}, "model is invalid"),
    ({"model_provider": "Bad Provider"}, "model_provider is invalid"),
    ({"model": 3}, "must be text"),
    ({"route": "primary"}, "Unknown Pi option fields: route"),
    ({"model": None}, "cannot be null"),
])
def test_pi_run_options_reject_invalid_values(options, error):
    with pytest.raises(ValueError, match=error):
        PI_OPTIONS.normalize(options)


def test_pi_run_options_null_override_clears_session_default():
    merged = PI_OPTIONS.merge({"model": "a", "reasoning_effort": "high"},
                              {"reasoning_effort": None, "model": "b"})
    assert merged == {"model": "b"}
    assert PI_OPTIONS.summarize({"model_provider": "p", "model": "m"}) == {
        "model": "m", "model_provider": "p"}


@pytest.mark.parametrize("model", ["", "--api-key", "model\n--tools", "a" * 300])
def test_pi_profile_rejects_invalid_model(tmp_path, model):
    with pytest.raises(ValueError, match="Pi provider or model"):
        load_agent_profile_definitions(_profile_file(tmp_path, model=model))


def test_pi_parser_retains_only_final_text():
    parser = PiJsonlParser()
    assert parser.feed_line("not JSON") is None
    assert parser.feed_line(json.dumps({"type": "session", "id": "private-id"})).type == "thread_started"
    assert parser.native_session_id is None
    parser.feed_line(json.dumps({"type": "session", "id": PI_ID}))
    assert parser.native_session_id == PI_ID
    assert parser.keeps_native_session_id is True
    assert parser.feed_line(json.dumps({"type": "message_update", "secret": "ignore"})) is None
    final = parser.feed_line(json.dumps({
        "type": "message_end",
        "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "private"},
            {"type": "text", "text": "done"},
        ]},
    }))
    assert final.type == "agent_message"
    assert final.data == {"text": "done"}
    assert "private" not in str(final.as_dict())
    assert parser.feed_line('{"type":"agent_end","messages":[]}').type == "completed"
    assert parser.done is True
    assert parser.final_message == "done"
    assert parser.policy_violation is False


def _assistant(stop, text=None):
    content = [{"type": "thinking", "thinking": ""}]
    if text is not None:
        content.append({"type": "text", "text": text})
    return json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": stop, "content": content,
        "errorMessage": "503: no channel" if stop == "error" else None}})


def test_pi_1x_failed_retries_end_as_error_not_completed():
    parser = PiJsonlParser()
    types = []
    for _ in range(2):
        types.append(parser.feed_line(_assistant("error", "partial")).type)
        types.append(parser.feed_line('{"type":"agent_end","messages":[],"willRetry":true}').type)
    types.append(parser.feed_line(_assistant("error")).type)
    types.append(parser.feed_line('{"type":"agent_end","messages":[],"willRetry":false}').type)
    assert parser.feed_line('{"type":"agent_settled","aborted":false}') is None
    assert "completed" not in types and types[-1] == "error"
    assert parser.done and parser.final_message is None
    assert "503" not in str(types)


def test_pi_1x_retry_that_succeeds_completes_with_its_text():
    parser = PiJsonlParser()
    parser.feed_line(_assistant("error", "partial"))
    assert parser.feed_line('{"type":"agent_end","messages":[],"willRetry":true}').type == "status"
    assert not parser.done
    assert parser.feed_line(_assistant("stop", "pong")).type == "agent_message"
    assert parser.feed_line('{"type":"agent_end","messages":[],"willRetry":false}').type == "completed"
    assert parser.feed_line('{"type":"agent_settled","aborted":false}') is None
    assert parser.final_message == "pong"


def test_pi_parser_records_shell_commands_without_output():
    parser = PiJsonlParser()
    started = parser.feed_line(json.dumps({
        "type": "tool_execution_start", "toolCallId": "call_1", "toolName": "bash",
        "args": {"command": "echo TC-PI > a.txt"}}))
    assert started.type == "command_started"
    assert started.data == {"tool": "bash", "command": "echo TC-PI > a.txt", "item_id": "call_1"}
    done = parser.feed_line(json.dumps({
        "type": "tool_execution_end", "toolCallId": "call_1", "toolName": "bash", "isError": False,
        "result": {"content": [{"type": "text", "text": "SECRET-OUTPUT"}],
                   "structuredContent": {"output": "SECRET-OUTPUT", "exit_code": 0}}}))
    assert done.type == "command_completed"
    assert done.data == {"tool": "bash", "status": "completed", "exit_code": 0, "item_id": "call_1"}
    assert "SECRET-OUTPUT" not in str(done.as_dict())
    parser.feed_line(json.dumps({
        "type": "tool_execution_start", "toolCallId": "call_2", "toolName": "powershell",
        "args": {"command": "Get-Item nope"}}))
    failed = parser.feed_line(json.dumps({
        "type": "tool_execution_end", "toolCallId": "call_2", "toolName": "powershell", "isError": True,
        "result": {"content": [], "structuredContent": {"exit_code": 1}}}))
    assert failed.data["status"] == "failed" and failed.data["exit_code"] == 1
    # Provider ids such as "call_x|fc_y" still pair; they are just not shown.
    parser.feed_line(json.dumps({
        "type": "tool_execution_start", "toolCallId": "call_x|fc_y", "toolName": "bash",
        "args": {"command": "true"}}))
    paired = parser.feed_line(json.dumps({
        "type": "tool_execution_end", "toolCallId": "call_x|fc_y", "isError": False,
        "result": {"structuredContent": {"exit_code": 0}}}))
    assert paired.type == "command_completed" and paired.data["item_id"] is None
    # Non-shell tools and unmatched ends are not commands.
    assert parser.feed_line(json.dumps({
        "type": "tool_execution_start", "toolCallId": "call_3", "toolName": "write",
        "args": {"path": "a.txt", "content": "x"}})) is None
    assert parser.feed_line(json.dumps({
        "type": "tool_execution_end", "toolCallId": "call_3", "isError": False, "result": {}})) is None
    assert parser.policy_violation is False


def test_pi_parser_rejects_oversized_line():
    oversized = PiJsonlParser()
    assert oversized.feed_line("x" * (256 * 1024 + 1)).type == "error"
    assert oversized.policy_violation


def test_pi_parser_reports_sparse_progress_without_leaking_deltas():
    parser = PiJsonlParser()
    update = json.dumps({
        "type": "message_update",
        "assistantMessageEvent": {"type": "thinking_delta", "delta": "private canary"},
    })
    assert all(parser.feed_line(update) is None for _ in range(31))
    progress = parser.feed_line(update)
    assert progress.type == "status"
    assert "private canary" not in str(progress.as_dict())
    assert parser.update_count == 32


def test_pi_fake_cli_runs_through_managed_service(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entry = tmp_path / "cli.js"
    flag = tmp_path / "mismatch"
    entry.write_text(
        f"FIRST, MISMATCH, FLAG = {PI_ID!r}, {OTHER_PI_ID!r}, {str(flag)!r}\n"
        "import json,os,sys\n"
        "assert '--no-tools' in sys.argv and '--no-context-files' in sys.argv\n"
        "assert os.environ.get('EXAMPLE_PI_KEY') == 'fixture-key'\n"
        "assert '--no-session' not in sys.argv\n"
        "resumed = sys.argv[sys.argv.index('--session') + 1] if '--session' in sys.argv else None\n"
        "sid = (MISMATCH if os.path.exists(FLAG) else resumed) or FIRST\n"
        "print(json.dumps({'type':'session','id':sid}),flush=True)\n"
        "text = 'PI_AGAIN ' + resumed if resumed else 'PI_OK'\n"
        "print(json.dumps({'type':'message_end','message':{'role':'assistant','content':[{'type':'text','text':text}]}}),flush=True)\n"
        "print(json.dumps({'type':'agent_end','messages':[]}),flush=True)\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text("EXAMPLE_PI_KEY=fixture-key\nOTHER_KEY=never-copy\n", encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_exec_commands",
                        lambda self: {"node": [sys.executable]})
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(),
        enable_agent_catalog=False,
        agent_profile_config_path=_profile_file(tmp_path),
        agent_env_file=env_file, pi_cli_entry=entry,
    )
    try:
        def finish(session_id, prompt):
            started = service.agent_run_start(session_id, prompt)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                inspected = service.agent_run_inspect(session_id, started["run_id"])
                if inspected["state"] not in {"queued", "running"}:
                    break
                time.sleep(0.05)
            return inspected, service.agent_run_result(session_id, started["run_id"])

        created = service.agent_session_create(profile="pi-qwen", sandbox="read-only")
        inspected, result = finish(created["session_id"], "reply")
        assert inspected["state"] == "succeeded"
        assert result["result"] == "PI_OK"
        assert "OTHER_KEY" not in str(result)
        inspected, result = finish(created["session_id"], "again")
        assert inspected["state"] == "succeeded"
        assert result["result"] == f"PI_AGAIN {PI_ID}"
        flag.write_text("", encoding="utf-8")
        inspected, result = finish(created["session_id"], "third")
        assert inspected["state"] == "failed"
        assert "different native session id" in str(result)
        entry.write_text("print('replaced')\n", encoding="utf-8")
        second = service.agent_session_create(profile="pi-qwen", sandbox="read-only")
        with pytest.raises(RuntimeError, match=r"^Pi CLI entry changed since service startup$"):
            service.agent_run_start(second["session_id"], "reply")
    finally:
        service.shutdown()


def test_pi_session_defaults_and_run_overrides_reach_pi(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entry = tmp_path / "cli.js"
    entry.write_text(
        f"SID = {PI_ID!r}\n"
        "import json,sys\n"
        "routing = ' '.join(sys.argv[1:sys.argv.index('--mode')])\n"
        "print(json.dumps({'type':'session','id':SID}),flush=True)\n"
        "print(json.dumps({'type':'message_end','message':{'role':'assistant','content':[{'type':'text','text':routing}]}}),flush=True)\n"
        "print(json.dumps({'type':'agent_end','messages':[]}),flush=True)\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text("EXAMPLE_PI_KEY=fixture-key\n", encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_exec_commands",
                        lambda self: {"node": [sys.executable]})
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(),
        enable_agent_catalog=False,
        agent_profile_config_path=_profile_file(tmp_path),
        agent_env_file=env_file, pi_cli_entry=entry,
    )
    try:
        def finish(session_id, options=None):
            started = service.agent_run_start(session_id, "reply", options=options)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                inspected = service.agent_run_inspect(session_id, started["run_id"])
                if inspected["state"] not in {"queued", "running"}:
                    break
                time.sleep(0.05)
            assert inspected["state"] == "succeeded"
            return service.agent_run_result(session_id, started["run_id"])["result"]

        created = service.agent_session_create(
            profile="pi-qwen", sandbox="read-only",
            options={"model": "bnuapi/qwen4-35b-a3b", "reasoning_effort": "low"})
        sid = created["session_id"]
        assert created["options"] == {"model": "bnuapi/qwen4-35b-a3b", "reasoning_effort": "low"}
        assert finish(sid) == "--model bnuapi/qwen4-35b-a3b --thinking low"
        assert finish(sid, {"model": "other-model", "reasoning_effort": None}) == (
            "--provider example-provider --model other-model")
        # The override was for one run only; the session default stays.
        assert finish(sid) == "--model bnuapi/qwen4-35b-a3b --thinking low"
        with pytest.raises(ValueError, match="Unknown Pi option fields"):
            service.agent_run_start(sid, "reply", options={"add_dirs": ["x"]})
    finally:
        service.shutdown()


def test_pi_cancel_and_hard_timeout_stop_managed_process(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entry = tmp_path / "cli.js"
    entry.write_text(
        "import json,time\n"
        "print(json.dumps({'type':'session','id':'fixture-id'}),flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text("EXAMPLE_PI_KEY=fixture-key\n", encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_exec_commands",
                        lambda self: {"node": [sys.executable]})
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(),
        enable_agent_catalog=False,
        agent_profile_config_path=_profile_file(tmp_path),
        agent_env_file=env_file, pi_cli_entry=entry,
    )
    try:
        session = service.agent_session_create(profile="pi-qwen", sandbox="read-only")
        run = service.agent_run_start(session["session_id"], "wait")
        cancelled = service.agent_run_cancel(session["session_id"], run["run_id"])
        assert cancelled["state"] == "cancelled"
        _, record = service._get_agent_run(session["session_id"], run["run_id"])
        assert service.processes.status(record.process_id)["running"] is False

        session = service.agent_session_create(profile="pi-qwen", sandbox="read-only")
        run = service.agent_run_start(
            session["session_id"], "wait", max_runtime_seconds=1,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            inspected = service.agent_run_inspect(session["session_id"], run["run_id"])
            if inspected["state"] not in {"queued", "running"}:
                break
            time.sleep(0.05)
        assert inspected["state"] == "timed_out"
        _, record = service._get_agent_run(session["session_id"], run["run_id"])
        assert service.processes.status(record.process_id)["running"] is False
    finally:
        service.shutdown()
