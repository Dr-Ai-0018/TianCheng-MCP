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


from agent_runtime_fakes import (TERMINAL_STATES, _wait_for_run, _FakeParser, _FakeAdapter, _BadPrefixAdapter)


def test_claude_command_keeps_tool_limits_without_suppressing_user_settings() -> None:
    registry = AgentProfileRegistry({"claude": ["claude"]})
    profile = registry.get("claude-default")
    command = registry.build_command(
        profile,
        ["C:/tools/claude.exe"],
        prompt="检查项目",
        cwd="E:/ExampleWorkspace",
        sandbox="read-only",
    )
    assert command == [
        "C:/tools/claude.exe",
        "-p",
        "检查项目",
        "--output-format",
        "stream-json",
        "--verbose",
        "--safe-mode",
        "--no-chrome",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "plan",
        "--tools",
        "Read,Glob,Grep",
    ]
    resumed = registry.build_command(
        profile,
        ["C:/tools/claude.exe"],
        prompt="继续",
        cwd="E:/ExampleWorkspace",
        sandbox="workspace-write",
        native_session_id="claude_session_1",
    )
    assert resumed[1:3] == ["-p", "继续"]
    assert resumed[-2:] == ["--resume", "claude_session_1"]
    # workspace-write leaves each shell command to Claude's own auto mode.
    assert resumed[resumed.index("--permission-mode") + 1] == "auto"
    assert resumed[resumed.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write,Bash,PowerShell"
    assert "--allowedTools" not in resumed
    forbidden = {
        "--restricted",
        "--settings",
        "--agents",
        "--agent",
        "--plugin-dir",
        "--mcp-config",
        "--add-dir",
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--continue",
    }
    assert forbidden.isdisjoint(resumed)
    with pytest.raises(ValueError, match="NUL"):
        registry.build_command(
            profile,
            ["C:/tools/claude.exe"],
            prompt="bad\x00prompt",
            cwd="E:/ExampleWorkspace",
            sandbox="read-only",
        )

    trusted_registry = AgentProfileRegistry(
        {"claude": ["claude"]},
        profile_definitions=({
            "name": "claude-default", "provider": "claude-code",
            "provider_profile": "local-default", "claude_command_mode": "trusted-shell",
        },),
    )
    trusted = trusted_registry.get("claude-default")
    trusted_command = trusted_registry.build_command(
        trusted, ["C:/tools/claude.exe"], prompt="test", cwd="E:/ExampleWorkspace",
        sandbox="workspace-write",
    )
    assert trusted_command[trusted_command.index("--tools") + 1].endswith(",Bash,PowerShell")
    assert trusted_command[-2:] == ["--allowedTools", "Bash,PowerShell"]
    with pytest.raises(PermissionError, match="workspace-write"):
        trusted_registry.build_command(
            trusted, ["C:/tools/claude.exe"], prompt="test", cwd="E:/ExampleWorkspace",
            sandbox="read-only",
        )



def test_claude_trusted_shell_requires_host_and_external_exec(workspace, tmp_path) -> None:
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(), enable_agent_catalog=False,
    )
    service.agent_profiles = AgentProfileRegistry(
        {"claude": [sys.executable]},
        profile_definitions=({
            "name": "claude-trusted", "provider": "claude-code",
            "provider_profile": "local-default", "claude_command_mode": "trusted-shell",
        },),
    )
    try:
        with pytest.raises(PermissionError, match="workspace-write"):
            service.agent_session_create(profile="claude-trusted", sandbox="read-only")
        created = service.agent_session_create(profile="claude-trusted")
        assert created["claude_command_mode"] == "trusted-shell"
        assert created["claude_command_scope"] == "host-user"
        assert created["host_command_scope"] == "host-user"
        external = tmp_path / "external"
        external.mkdir()
        service.access_policy = AccessPolicy(
            workspace, [AccessRule(workspace, "full"), AccessRule(external, "full")],
        )
        with pytest.raises(PermissionError, match="does not allow"):
            service.agent_session_create(profile="claude-trusted", cwd=str(external))
        service.access_policy = AccessPolicy(
            workspace, [AccessRule(workspace, "full"), AccessRule(external, "full", allow_exec=True)],
        )
        external_session = service.agent_session_create(profile="claude-trusted", cwd=str(external))
        service.access_policy = AccessPolicy(
            workspace, [AccessRule(workspace, "full"), AccessRule(external, "full")],
        )
        with pytest.raises(PermissionError, match="does not allow"):
            service.agent_run_start(external_session["session_id"], "must not launch")
        service.agent_profiles._profiles["claude-trusted"] = replace(
            service.agent_profiles.get("claude-trusted"), claude_command_mode="off"
        )
        with pytest.raises(PermissionError, match="profile changed"):
            service.agent_run_start(created["session_id"], "must not launch")
    finally:
        service.shutdown()



def test_claude_trusted_shell_stops_on_exec_policy_reload(workspace, tmp_path) -> None:
    external = tmp_path / "external"
    external.mkdir()
    policy_path = tmp_path / "access-policy.json"
    allowed = AccessPolicy(
        workspace, [AccessRule(workspace, "full"), AccessRule(external, "full", allow_exec=True)],
    )
    policy_path.write_text(json.dumps(allowed.to_payload()), encoding="utf-8")
    script = tmp_path / "slow_claude.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    prefix = [sys.executable, str(script)]
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy_path=policy_path,
        agent_source_policy=AgentSourcePolicy.empty(), enable_agent_catalog=False,
    )
    service._agent_only_commands["claude"] = prefix
    service.agent_profiles = AgentProfileRegistry(
        {"claude": prefix},
        profile_definitions=({
            "name": "claude-trusted", "provider": "claude-code",
            "provider_profile": "local-default", "claude_command_mode": "trusted-shell",
        },),
    )
    try:
        session = service.agent_session_create(profile="claude-trusted", cwd=str(external))
        started = service.agent_run_start(session["session_id"], "wait")
        assert started["state"] == "running"
        revoked = AccessPolicy(
            workspace, [AccessRule(workspace, "full"), AccessRule(external, "full")],
        )
        policy_path.write_text(json.dumps(revoked.to_payload()), encoding="utf-8")
        reloaded = service.reload_access_policy()
        assert reloaded["revoked_host_shell_runs"] == reloaded["revoked_claude_runs"] == 1
        assert service.reload_access_policy()["revoked_host_shell_runs"] == 0
        assert service.agent_run_inspect(session["session_id"], started["run_id"])["state"] == "cancelled"
    finally:
        service.shutdown()



@pytest.mark.parametrize(
    ("provider", "mode"),
    (("claude-code", "approved-tools"), ("claude-code", ["trusted-shell"]),
     ("codex", "trusted-shell")),
)
def test_claude_command_profile_config_rejects_invalid_modes(
    tmp_path, provider, mode
) -> None:
    config = tmp_path / "profiles.json"
    config.write_text(json.dumps({
        "version": 2, "inherit_defaults": True,
        "profiles": [{
            "name": "agent-example", "provider": provider,
            "provider_profile": "local-default", "auth": {"mode": "existing-login"},
            "claude_command_mode": mode,
        }],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="claude_command_mode"):
        load_agent_profile_definitions(config)



def test_claude_stream_json_parser_ignores_tool_payloads_and_redacts() -> None:
    parser = ClaudeJsonlParser()
    started = parser.feed_line(
        json.dumps(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "claude_session_1",
            }
        )
    )
    assert started is not None
    assert started.type == "thread_started"
    assert parser.native_session_id == "claude_session_1"
    assert parser.feed_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "input": {"secret": "do-not-store"}}
                    ]
                },
            }
        )
    ) is None
    result = parser.feed_line(
        json.dumps(
            {
                "type": "result",
                "session_id": "claude_session_1",
                "is_error": False,
                "result": "EXAMPLE_AGENT_KEY=fixture-secret 完成",
            }
        )
    )
    assert result is not None
    assert result.type == "agent_message"
    assert "fixture-secret" not in result.summary
    assert parser.final_message is not None
    assert "fixture-secret" not in parser.final_message
    assert isinstance(ClaudeCodeAdapter(), AgentAdapter)



def test_agent_registry_exposes_capabilities_and_stable_unsupported_errors() -> None:
    registry = AgentProfileRegistry({"codex": ["codex"]})
    providers = registry.providers()
    assert providers == (
        {
            "provider": "codex",
            "display_name": "Codex",
            "available": True,
            "profiles": ["codex-default"],
            "tested_cli_version": None,
            "capabilities": {
                "create": True,
                "attach": True,
                "resume": True,
                "discover": False,
                "stream": True,
                "cancel": True,
                "steer": False,
                "interaction": False,
                "manual_approval": True,
                "fork": True,
                "review": True,
            },
        },
    )
    profile = registry.get("codex-default")
    assert profile.provider == "codex"
    assert profile.provider_profile == ""
    assert not hasattr(profile, "agent")
    assert not hasattr(profile, "codex_profile")
    assert not hasattr(registry, "get_adapter")
    assert registry.profile_summaries() == (
        {
            "profile": "codex-default",
            "provider": "codex",
            "auth_mode": "existing-login",
            "runtime_home_isolated": False,
            "windows_home_preflight": "none",
        },
    )
    assert registry.adapter_for_profile(profile).provider == "codex"
    assert isinstance(CodexAdapter(), AgentAdapter)
    registry.require_capability(profile, "attach")
    with pytest.raises(ValueError, match="Unknown agent capability"):
        registry.require_capability(profile, "teleport")



def test_claude_agent_only_runtime_creates_resumes_and_attaches_catalog(
    workspace, tmp_path, monkeypatch
) -> None:
    claude_root = tmp_path / ".claude" / "projects"
    history = claude_root / "project" / "claude_catalog_1.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "claude_catalog_1",
                "cwd": str(workspace),
                "timestamp": "2026-08-30T11:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    policy = AgentSourcePolicy.from_payload(
        {
            "schema_version": 1,
            "sources": [
                {
                    "source_id": "src_claude_runtime",
                    "provider": "claude-code",
                    "root": str(claude_root),
                    "mode": "catalog-read",
                }
            ],
        }
    )
    argument_log = tmp_path / "claude-arguments.jsonl"
    script = tmp_path / "fake_claude.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "log = pathlib.Path(sys.argv[1])\n"
        "args = sys.argv[2:]\n"
        "if os.environ.get('EXAMPLE_AGENT_KEY'):\n"
        "    args.append('UNEXPECTED_AGENT_ENV')\n"
        "with log.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(args) + '\\n')\n"
        "session_id = args[args.index('--resume') + 1] if '--resume' in args else 'claude_new_1'\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':session_id}), flush=True)\n"
        "print(json.dumps({'type':'result','session_id':session_id,'is_error':False,'result':'claude ok'}), flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EXAMPLE_AGENT_KEY", "fixture-secret-never-log")
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        passthrough_env=("EXAMPLE_AGENT_KEY",),
        agent_source_policy=policy,
        agent_catalog_path=tmp_path / "state" / "catalog.sqlite3",
    )
    claude_prefix = [sys.executable, str(script), str(argument_log)]
    service._agent_only_commands["claude"] = claude_prefix
    service.agent_profiles = AgentProfileRegistry({"claude": claude_prefix})
    with pytest.raises(PermissionError, match="not allowlisted"):
        service.run_command("claude", ["--dangerously-skip-permissions"])

    created = service.agent_session_create(profile="claude-default")
    assert created["provider"] == "claude-code"
    first = service.agent_run_start(created["session_id"], "first")
    _wait_for_run(service, created["session_id"], first["run_id"])
    assert service.agent_run_result(created["session_id"], first["run_id"])[
        "result"
    ] == "claude ok"
    second = service.agent_run_start(created["session_id"], "second")
    _wait_for_run(service, created["session_id"], second["run_id"])

    service.agent_catalog_refresh("src_claude_runtime")
    record = service.agent_catalog_list(provider="claude-code")["conversations"][0]
    assert record["attachable"] is True
    attached = service.agent_session_attach(
        record["conversation_ref"], profile="claude-default"
    )
    attached_run = service.agent_run_start(attached["session_id"], "attached")
    _wait_for_run(service, attached["session_id"], attached_run["run_id"])

    calls = [
        json.loads(line)
        for line in argument_log.read_text(encoding="utf-8").splitlines()
    ]
    assert "--resume" not in calls[0]
    assert calls[1][calls[1].index("--resume") + 1] == "claude_new_1"
    assert calls[2][calls[2].index("--resume") + 1] == "claude_catalog_1"
    for call in calls:
        assert "--restricted" not in call
        assert "--safe-mode" in call
        assert "--strict-mcp-config" in call
        assert "--dangerously-skip-permissions" not in call
        assert "UNEXPECTED_AGENT_ENV" not in call


def test_claude_fork_command_and_parser_trust_only_init() -> None:
    registry = AgentProfileRegistry({"claude": ["claude"]})
    profile = registry.get("claude-default")
    common = dict(prompt="branch", cwd="E:/ExampleWorkspace", sandbox="read-only")
    fork = registry.build_command(profile, ["claude"], native_session_id="claude_base_1",
                                  action="fork", **common)
    assert fork[-3:] == ["--resume", "claude_base_1", "--fork-session"]
    plain = registry.build_command(profile, ["claude"], native_session_id="claude_base_1", **common)
    assert "--fork-session" not in plain
    with pytest.raises(ValueError, match="fork requires"):
        registry.build_command(profile, ["claude"], action="fork", **common)
    with pytest.raises(NotImplementedError, match="does not support review"):
        registry.build_command(profile, ["claude"], native_session_id="claude_base_1",
                               action="review", **common)
    assert registry.providers()[0]["capabilities"]["fork"] is True
    parser = ClaudeJsonlParser()
    # A missing --resume target skips init; the error result's id is throwaway.
    parser.feed_line(json.dumps({"type": "result", "session_id": "claude_throwaway",
                                 "is_error": True, "subtype": "error_during_execution"}))
    assert parser.native_session_id is None


def test_claude_fork_rebinds_session_and_failed_fork_keeps_binding(workspace, tmp_path) -> None:
    argument_log = tmp_path / "claude-fork.jsonl"
    script = tmp_path / "fake_claude_fork.py"
    script.write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[2:]\n"
        "with pathlib.Path(sys.argv[1]).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(args) + '\\n')\n"
        "resumed = args[args.index('--resume') + 1] if '--resume' in args else None\n"
        "if resumed == 'claude_gone':\n"
        "    print(json.dumps({'type':'result','session_id':'claude_throwaway','is_error':True,"
        "'subtype':'error_during_execution'}), flush=True)\n"
        "    raise SystemExit(1)\n"
        "sid = 'claude_fork_1' if '--fork-session' in args else (resumed or 'claude_base_1')\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':sid}), flush=True)\n"
        "print(json.dumps({'type':'result','session_id':sid,'is_error':False,'result':'ok ' + sid}), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    prefix = [sys.executable, str(script), str(argument_log)]
    service._agent_only_commands["claude"] = prefix
    service.agent_profiles = AgentProfileRegistry({"claude": prefix})
    sid = service.agent_session_create(profile="claude-default")["session_id"]
    with pytest.raises(ValueError, match="fork requires"):
        service.agent_run_start(sid, "too early", None, "fork")

    first = service.agent_run_start(sid, "first")
    _wait_for_run(service, sid, first["run_id"])
    forked = service.agent_run_start(sid, "branch", None, "fork")
    _wait_for_run(service, sid, forked["run_id"])
    assert forked["run_action"] == "fork"
    assert service.agent_run_result(sid, forked["run_id"])["result"] == "ok claude_fork_1"
    assert service.agent_session_inspect(sid)["native_session_id"] == "claude_fork_1"
    after = service.agent_run_start(sid, "after fork")
    _wait_for_run(service, sid, after["run_id"])

    calls = [json.loads(line) for line in argument_log.read_text(encoding="utf-8").splitlines()]
    assert calls[1][-3:] == ["--resume", "claude_base_1", "--fork-session"]
    assert calls[2][-2:] == ["--resume", "claude_fork_1"]

    gone = service.agent_session_create(profile="claude-default")["session_id"]
    service._agent_sessions[gone].native_session_id = "claude_gone"
    failed = service.agent_run_start(gone, "branch", None, "fork")
    assert _wait_for_run(service, gone, failed["run_id"])["state"] == "failed"
    assert service.agent_session_inspect(gone)["native_session_id"] == "claude_gone"
