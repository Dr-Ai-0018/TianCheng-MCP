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


def test_codex_profile_command_is_server_owned_and_bounded() -> None:
    registry = AgentProfileRegistry(["codex"])
    profile = registry.get("codex-default")
    command = registry.build_command(
        profile,
        ["node", "C:/tools/codex.js"],
        prompt="检查项目",
        cwd="E:/ExampleWorkspace",
        sandbox="read-only",
    )
    assert command == [
        "node",
        "C:/tools/codex.js",
        "exec",
        "--json",
        "-s",
        "read-only",
        "-C",
        "E:/ExampleWorkspace",
        "检查项目",
    ]
    with pytest.raises(ValueError, match="sandbox"):
        registry.build_command(
            profile,
            ["node", "codex.js"],
            prompt="x",
            cwd="E:/ExampleWorkspace",
            sandbox="danger-full-access",
        )
    with pytest.raises(ValueError, match="Unknown agent profile"):
        registry.get("arbitrary")



def test_profile_overlay_retains_defaults_and_can_explicitly_disable_one() -> None:
    registry = AgentProfileRegistry(
        ["codex", "claude"],
        profile_definitions=(
            {
                "name": "isolated-agent",
                "provider": "codex",
                "provider_profile": "isolated-agent",
                "codex_home": "E:/ExampleWorkspace/AgentHomes/IsolatedCodex",
                "credential_env": "ISOLATED_AGENT_KEY",
                "auth_mode": "env",
                "enabled": True,
            },
        ),
    )
    assert registry.names() == ("claude-default", "codex-default", "isolated-agent")

    disabled = AgentProfileRegistry(
        ["codex", "claude"],
        profile_definitions=(
            {
                "name": "claude-default",
                "provider": "claude-code",
                "provider_profile": "local-default",
                "credential_env": None,
                "auth_mode": "existing-login",
                "enabled": False,
            },
        ),
    )
    assert disabled.names() == ("codex-default",)

    with pytest.raises(ValueError, match="cannot change provider"):
        AgentProfileRegistry(
            ["codex", "claude"],
            profile_definitions=(
                {
                    "name": "claude-default",
                    "provider": "codex",
                    "provider_profile": "example-provider",
                    "credential_env": "EXAMPLE_AGENT_KEY",
                    "auth_mode": "env",
                    "enabled": True,
                },
            ),
            inherit_default_profiles=False,
        )



@pytest.mark.parametrize(
    "auth",
    (
        {"mode": "existing-login", "credential_env": "SHOULD_NOT_EXIST"},
        {"mode": "env"},
        {"mode": "unknown"},
    ),
)
def test_profile_config_rejects_ambiguous_or_unknown_auth(
    tmp_path, auth
) -> None:
    config = tmp_path / "agent-profiles.json"
    config.write_text(
        json.dumps(
            {
                "version": 2,
                "inherit_defaults": True,
                "profiles": [
                    {
                        "name": "claude-default",
                        "provider": "claude-code",
                        "provider_profile": "local-default",
                        "auth": auth,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_agent_profile_definitions(config)



def test_codex_native_invocation_options_render_for_exec() -> None:
    registry = AgentProfileRegistry(["codex"])
    profile = registry.get("codex-default")
    command = registry.build_command(
        profile,
        ["codex"],
        prompt="检查参数",
        cwd="E:/ExampleWorkspace",
        sandbox="workspace-write",
        invocation_options={
            "ask_for_approval": "on-request",
            "search": True,
            "model": "gpt-5.6-luna",
            "reasoning_effort": "max",
            "model_provider": "example-provider",
            "config": ["web_search=\"cached\"", "features.example=true"],
            "enable": ["alpha_one", "alpha_two"],
            "disable": ["legacy_one"],
            "strict_config": True,
            "images": ["E:/ExampleWorkspace/image.png"],
            "oss": True,
            "local_provider": "ollama",
            "approve_for_me": True,
            "add_dirs": ["E:/ExampleWorkspace/extra"],
            "thread_source": "tiancheng-mcp",
            "skip_git_repo_check": True,
            "ignore_user_config": False,
            "ignore_rules": False,
            "output_schema": "E:/ExampleWorkspace/schema.json",
            "color": "never",
            "output_last_message": "E:/ExampleWorkspace/result.txt",
        },
    )
    assert command[:6] == ["codex", "--search", "exec", "--json", "-c", 'approval_policy="on-request"']
    assert command[6:9] == [
        "-C",
        "E:/ExampleWorkspace",
        "-m",
    ]
    assert "-s" not in command
    assert "-a" not in command
    assert "--ignore-user-config" not in command
    assert "--ignore-rules" not in command
    assert command[-1] == "检查参数"
    assert command.count("-c") == 5
    assert command[command.index("-m") + 1] == "gpt-5.6-luna"
    assert "model_reasoning_effort=\"max\"" in command
    assert "model_provider=\"example-provider\"" in command
    assert command[command.index("--local-provider") + 1] == "ollama"
    assert command[command.index("--thread-source") + 1] == "tiancheng-mcp"
    assert command[command.index("--output-schema") + 1].endswith("schema.json")

    leading_flag_prompt = registry.build_command(
        profile,
        ["codex"],
        prompt="--help is prompt text",
        cwd="E:/ExampleWorkspace",
        sandbox="read-only",
    )
    assert leading_flag_prompt[-2:] == ["--", "--help is prompt text"]

    fork = registry.build_command(
        profile,
        ["codex"],
        prompt="",
        cwd="E:/ExampleWorkspace",
        sandbox="read-only",
        native_session_id="thr_source",
        invocation_options={"model": "gpt-5.6-sol"},
        action="fork",
    )
    assert fork[-3:] == ["gpt-5.6-sol", "fork", "thr_source"]

    review = registry.build_command(
        profile,
        ["codex"],
        prompt="只看并发问题",
        cwd="E:/ExampleWorkspace",
        sandbox="read-only",
        invocation_options={
            "review_base": "main",
            "review_title": "Native option review",
        },
        action="review",
    )
    assert review[-6:] == [
        "review",
        "--base",
        "main",
        "--title",
        "Native option review",
        "只看并发问题",
    ]



@pytest.mark.parametrize("action", ["new", "continue", "fork", "review"])
@pytest.mark.parametrize("policy", ["never", "on-request"])
def test_codex_approval_request_reaches_exec_config(action, policy):
    registry = AgentProfileRegistry(["codex"])
    command = registry.build_command(
        registry.get("codex-default"), ["codex"], prompt="check",
        cwd="E:/ExampleWorkspace", sandbox="read-only",
        native_session_id="thread-id" if action in {"continue", "fork"} else None,
        invocation_options={"ask_for_approval": policy},
        action="continue" if action == "new" else action,
    )
    assert "-a" not in command
    assert command[command.index("-c") + 1] == 'approval_policy=' + json.dumps(policy)
    assert command[command.index("-s") + 1] == "read-only"
    assert not any("approvals_reviewer" in arg for arg in command)



def test_auto_review_rejects_conflicting_approval_and_sandbox():
    registry = AgentProfileRegistry(["codex"])
    for sandbox, options, error in (
        ("workspace-write", {"approve_for_me": True, "ask_for_approval": "never"}, "conflicts"),
        ("read-only", {"approve_for_me": True}, "requires"),
    ):
        with pytest.raises(ValueError, match=error):
            registry.build_command(
                registry.get("codex-default"), ["codex"], prompt="check",
                cwd="E:/ExampleWorkspace", sandbox=sandbox, invocation_options=options,
            )



def test_codex_options_validate_merge_clear_and_high_risk_flags() -> None:
    defaults = normalize_codex_options(
        {
            "model": "gpt-5.6-sol",
            "search": True,
            "config": ["model_reasoning_effort=\"high\""],
        }
    )
    merged = merge_codex_options(
        defaults,
        {"model": "gpt-5.6-terra", "search": None},
    )
    assert merged == {
        "model": "gpt-5.6-terra",
        "config": ("model_reasoning_effort=\"high\"",),
    }
    with pytest.raises(ValueError, match="Unknown Codex option"):
        normalize_codex_options({"raw_args": ["--yolo"]})
    with pytest.raises(ValueError, match="dotted key=value"):
        normalize_codex_options({"config": ["not-a-pair"]})
    with pytest.raises(PermissionError, match="server-side policy"):
        normalize_codex_options({"config": ["sandbox_mode=\"danger-full-access\""]})
    with pytest.raises(PermissionError, match="credentials"):
        normalize_codex_options({"config": ["telemetry.api_key=\"secret\""]})
    with pytest.raises(PermissionError, match="server-owned"):
        normalize_codex_options({"thread_source": "spoofed-source"})

    registry = AgentProfileRegistry(["codex"])
    profile = registry.get("codex-default")
    with pytest.raises(PermissionError, match="externally isolated"):
        registry.build_command(
            profile,
            ["codex"],
            prompt="x",
            cwd="E:/ExampleWorkspace",
            sandbox="workspace-write",
            invocation_options={
                "dangerously_bypass_approvals_and_sandbox": True
            },
        )
    with pytest.raises(ValueError, match="JSONL parser"):
        registry.build_command(
            profile,
            ["codex"],
            prompt="x",
            cwd="E:/ExampleWorkspace",
            sandbox="read-only",
            invocation_options={"color": "always"},
        )
    with pytest.raises(ValueError, match="both enabled and disabled"):
        registry.build_command(
            profile,
            ["codex"],
            prompt="x",
            cwd="E:/ExampleWorkspace",
            sandbox="read-only",
            invocation_options={"enable": ["x"], "disable": ["x"]},
        )
    with pytest.raises(ValueError, match="mutually exclusive"):
        registry.build_command(
            profile,
            ["codex"],
            prompt="",
            cwd="E:/ExampleWorkspace",
            sandbox="read-only",
            invocation_options={
                "review_uncommitted": True,
                "review_base": "main",
            },
            action="review",
        )



def test_codex_jsonl_parser_extracts_thread_and_final_message() -> None:
    parser = CodexJsonlParser()
    assert not hasattr(parser, "feed")
    events = [
        event
        for line in [
            "not json",
            '{"type":"thread.started","thread_id":"thr_123"}',
            '{"type":"item.completed","item":{"type":"agent_message","text":"完成检查"}}',
            '{"type":"turn.completed"}',
        ]
        if (event := parser.feed_line(line)) is not None
    ]
    assert [event.type for event in events] == ["thread_started", "agent_message", "status"]
    assert parser.native_session_id == "thr_123"
    assert events[0].as_dict()["data"] == {"native_session_id": "thr_123"}
    assert parser.final_message == "完成检查"
    assert events[1].as_dict()["data"] == {"text": "完成检查"}
    assert events[-1].seq == 2



def test_event_parser_redacts_secrets_and_bounds_data() -> None:
    redacted, clipped = redact_text("Authorization: Bearer abcdefghijklmnop")
    assert "abcdefghijklmnop" not in redacted
    assert "<redacted>" in redacted
    assert clipped is False
    parser = CodexJsonlParser()
    event = parser.feed_line(
        '{"type":"error","message":"EXAMPLE_AGENT_KEY=super-secret-value"}'
    )
    assert event is not None
    assert "super-secret-value" not in event.summary
    assert "super-secret-value" not in str(event.data)



@pytest.mark.parametrize(
    "secret",
    [
        "sk-example1234567890",
        "github_pat_example1234567890",
        "ghp_example1234567890",
        "gho_example1234567890",
        "glpat-example1234567890",
        "xoxb-example-1234567890",
    ],
)
def test_agent_redaction_removes_bare_provider_tokens(secret: str) -> None:
    redacted, clipped = redact_text(f"provider error: {secret}")
    assert secret not in redacted
    assert redacted == "provider error: <redacted>"
    assert clipped is False



def test_agent_failure_is_bounded_and_redacted(workspace, tmp_path) -> None:
    script = tmp_path / "fake_failed_codex.py"
    script.write_text(
        "import sys\n"
        "sys.stderr.write('EXAMPLE_AGENT_KEY=super-secret-value ' + ('x' * 50000))\n"
        "raise SystemExit(3)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    session = service.agent_session_create()
    started = service.agent_run_start(session["session_id"], "fail")
    inspected = _wait_for_run(service, session["session_id"], started["run_id"])
    page = service.agent_run_events(session["session_id"], started["run_id"])

    assert inspected["state"] == "failed"
    assert inspected["exit_code"] == 3
    assert len(page["events"]) == 1
    error = page["events"][0]
    assert error["type"] == "error"
    assert "super-secret-value" not in json.dumps(error)
    assert "<redacted>" in json.dumps(error)
    assert error["truncated"] is True



@pytest.mark.parametrize("config", [
    'notify=["tiancheng-review-nonexistent-command"]', 'notify=[]',
    'notify.command="unused"', 'NOTIFY=[]',
    'windows.sandbox="unelevated"', 'windows={sandbox="mxc"}',
    'permissions.custom.filesystem={"/"="write"}',
    'permissions={custom={network={enabled=true}}}',
    'default_permissions=":danger-full-access"',
    'approvals_reviewer="user"', 'include_permissions_instructions=false',
    'features={elevated_windows_sandbox=false}', 'features={}',
    'features.elevated_windows_sandbox=false',
    'features.enable_experimental_windows_sandbox=true',
    'features.experimental_windows_sandbox=true',
    'features.windows_sandbox_service=false',
    'features.use_linux_sandbox_bwrap=false',
    'features.exec_permission_approvals=false',
    'features.request_permissions=true', 'features.request_permissions_tool=true',
    'features.guardian_approval=false', 'features.write_stdin_approval=false',
    'features.codex_hooks=true', 'features.hooks=true', 'features.plugin_hooks=true',
    'WINDOWS.sandbox="unelevated"',
])
def test_codex_security_config_is_server_owned(config):
    with pytest.raises(PermissionError, match="server-side policy"):
        normalize_codex_options({"config": [config]})



@pytest.mark.parametrize("option", ["enable", "disable"])
@pytest.mark.parametrize("feature", [
    "elevated_windows_sandbox", "enable_experimental_windows_sandbox",
    "experimental_windows_sandbox", "windows_sandbox_service",
    "use_linux_sandbox_bwrap", "exec_permission_approvals",
    "request_permissions", "request_permissions_tool",
    "guardian_approval", "write_stdin_approval", "codex_hooks", "hooks", "plugin_hooks",
    "ELEVATED_WINDOWS_SANDBOX", "elevated_windows_sandbox.extra",
])
def test_codex_security_feature_flags_are_server_owned(option, feature):
    with pytest.raises(PermissionError, match="server-side policy"):
        normalize_codex_options({option: [feature]})



def test_codex_nonsecurity_features_and_typed_approval_remain_available():
    normalized = normalize_codex_options({
        "config": ["features.example=true"], "enable": ["example_two"],
        "disable": ["example_three"], "ask_for_approval": "never",
    })
    assert normalized["config"] == ("features.example=true",)
    assert normalized["enable"] == ("example_two",)
    assert normalized["disable"] == ("example_three",)
    assert normalized["ask_for_approval"] == "never"



@pytest.mark.parametrize("option", ["ignore_rules", "ignore_user_config"])
def test_codex_cannot_skip_host_rules_or_config(option):
    with pytest.raises(PermissionError, match="server-side policy"):
        normalize_codex_options({option: True})
    assert normalize_codex_options({option: False}) == {option: False}
    assert normalize_codex_options({option: None}, allow_null=True) == {option: None}


def test_durable_signature_home_keeps_the_persisted_rule(monkeypatch, tmp_path) -> None:
    """Persisted sessions resume only while this home rule stays the same."""
    from tiancheng_mcp.providers import profile_rules

    codex = CodexAdapter().profiles()[0]
    claude = ClaudeCodeAdapter().profiles()[0]
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "env-home"))
    assert Path(profile_rules("codex").signature_home(codex)) == tmp_path / "env-home"
    isolated = replace(codex, codex_home=str(tmp_path / "isolated"))
    assert profile_rules("codex").signature_home(isolated) == str(tmp_path / "isolated")
    monkeypatch.delenv("CODEX_HOME")
    assert Path(profile_rules("codex").signature_home(codex)) == Path.home() / ".codex"
    assert profile_rules("claude-code").signature_home(claude) == str(Path.home() / ".claude-code")


def test_profile_rules_reject_another_providers_settings() -> None:
    codex = CodexAdapter().profiles()[0]
    with pytest.raises(ValueError, match="claude_command_mode requires provider=claude-code"):
        replace(codex, claude_command_mode="trusted-shell")
    with pytest.raises(ValueError, match="pi_model requires provider=pi"):
        replace(codex, pi_model="example-model")
    pi = AgentProfile("pi-x", "pi", "pi", "", pi_provider="openai", pi_model="gpt-x")
    assert pi.allowed_sandboxes == frozenset({"read-only", "workspace-write"})
    with pytest.raises(ValueError, match="read-only, workspace-write only"):
        replace(pi, allowed_sandboxes=frozenset({"danger-full-access"}))


def test_profile_signature_keeps_pre_ag5c_values() -> None:
    """Hashes computed with the pre-AG5c flat AgentProfile; saved sessions depend on them."""
    import hashlib
    import json

    from tiancheng_mcp.durable_runtime import _canonical_default

    profiles = {
        "35398782bcf3f33f9ffe1122ed3d4cb7f046e17ae44dc8f989186602852797e1":
            AgentProfile("a", "codex", "codex", ""),
        "7ad39898cd8b58f4ad8b1e9574bfaf254f0d3631150c8567fe701edb284d83f4":
            AgentProfile("b", "codex", "codex", "x", codex_home="C:/h"),
        "3f3c5a881c7a51bf765620e8ed2047967cc719b43fc73db5bc47b4ea879b4f41":
            AgentProfile("c", "claude-code", "claude", "local-default", claude_command_mode="trusted-shell"),
        "1b800b7d69cde36e532431bf326383021d6870c62d285f94de6aa15420d61ff4":
            AgentProfile("d", "pi", "pi", "", pi_provider="openai", pi_model="gpt-x", auth_mode="env",
                         credential_env="K", allowed_sandboxes=frozenset({"read-only"})),
    }
    for expected, profile in profiles.items():
        text = json.dumps([profile.signature_fields(), ["id"]], sort_keys=True, default=_canonical_default)
        assert hashlib.sha256(text.encode()).hexdigest() == expected


def test_profile_provider_settings_live_in_options() -> None:
    codex = AgentProfile("b", "codex", "codex", "x", codex_home="C:/h")
    assert dict(codex.options) == {"codex_home": "C:/h"}
    assert codex.codex_home == "C:/h" and codex.claude_command_mode == "off"
    assert replace(codex, provider_profile="y").options == codex.options
    with pytest.raises(TypeError, match="Unknown agent profile settings"):
        AgentProfile("b", "codex", "codex", "x", sandbox_home="C:/h")


def test_pre_ag5c_session_records_are_upgraded_on_read() -> None:
    from tiancheng_mcp.durable_runtime import _upgrade_session_metadata

    claude = _upgrade_session_metadata({"provider": "claude-code", "claude_command_mode": "trusted-shell",
                                        "codex_defaults": {}})
    assert claude["profile_options"] == {"claude_command_mode": "trusted-shell"}
    assert claude["default_options"] == {} and "codex_defaults" not in claude
    codex = _upgrade_session_metadata({"provider": "codex", "claude_command_mode": "off",
                                       "codex_defaults": {"model": "m"}})
    assert codex["default_options"] == {"model": "m"} and codex["profile_options"] == {}
    current = {"provider": "codex", "default_options": {}, "profile_options": {}}
    assert _upgrade_session_metadata(current) is current


def test_writable_claude_and_pi_report_host_commands() -> None:
    """Claude auto mode and Pi's own tools run commands as the host user in workspace-write."""
    from tiancheng_mcp.agent_profile_rules import session_fields
    from tiancheng_mcp.providers import profile_rules

    for provider, options in (("claude-code", {"claude_command_mode": "off"}), ("pi", {})):
        rules = profile_rules(provider)
        assert session_fields(rules, options, "workspace-write")["host_command_scope"] == "host-user"
        assert session_fields(rules, options, "read-only")["host_command_scope"] == "none"
    # Codex and agy commands run inside their own sandboxes.
    for provider in ("codex", "agy"):
        assert profile_rules(provider).host_shell({}, "workspace-write") is False
