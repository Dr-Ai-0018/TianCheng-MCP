from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from tiancheng_mcp.environment_routing import RoutingPolicy, RoutingRuntime
from tiancheng_mcp.environment_admin import edit_routing, explain
from tiancheng_mcp.runtime_config import launcher_config, launcher_config_traced, runtime_arguments
from tiancheng_mcp.service import TianChengService


def rule(name="ROUTED_KEY", *, mcp=False, profiles=None, sources=None):
    return {"name": name, "sources": sources or ["process", "dotenv", "windows_user"],
            "targets": {"mcp": mcp, "agent_profiles": profiles or []}}


@pytest.mark.parametrize("mcp,agent", [(False, False), (False, True), (True, False), (True, True)])
def test_four_destinations_preserve_only_declared_values(mcp, agent):
    calls = []
    policy = RoutingPolicy.parse({"rules": [rule(mcp=mcp, profiles=["selected"] if agent else [])]})
    parent = {"ROUTED_KEY": "synthetic-secret", "UNLISTED": "legacy"}
    runtime = RoutingRuntime(policy, process=parent, user_lookup=lambda n: calls.append(n))
    runtime.apply_mcp(parent)
    assert (parent.get("ROUTED_KEY") == "synthetic-secret") == mcp
    assert parent["UNLISTED"] == "legacy"
    target = {"ROUTED_KEY": "must-be-replaced"}
    runtime.apply_agent(target, "selected")
    assert (target.get("ROUTED_KEY") == "synthetic-secret") == agent
    other = {"ROUTED_KEY": "must-be-removed"}
    runtime.apply_agent(other, "other")
    assert "ROUTED_KEY" not in other and not calls
    assert "synthetic-secret" not in json.dumps(runtime.summary()) + repr(runtime)


def test_configurable_source_priority_and_empty_process_value(tmp_path):
    path = tmp_path / "selected.env"
    path.write_text("ROUTED_KEY=dotenv-secret\nUNSELECTED=do-not-import\n")
    calls = []
    for sources, process, expected, source in [
        (["process", "dotenv", "windows_user"], {"ROUTED_KEY": ""}, "", "process"),
        (["dotenv", "process"], {"ROUTED_KEY": "parent"}, "dotenv-secret", "dotenv"),
        (["windows_user", "dotenv"], {}, "user-secret", "windows_user"),
    ]:
        runtime = RoutingRuntime(RoutingPolicy.parse({"rules": [rule(mcp=True, sources=sources)]}),
            path, process=process, user_lookup=lambda n: calls.append(n) or "user-secret")
        destination = {}
        runtime.apply_mcp(destination)
        assert destination == {"ROUTED_KEY": expected}
        assert runtime.summary()["rules"][0]["source"] == source
    assert calls == ["ROUTED_KEY"]


def test_disabled_targets_and_earlier_source_do_not_read_dotenv(tmp_path, monkeypatch):
    path = tmp_path / "unreadable.env"
    path.write_text("ROUTED_KEY=hidden")
    original = Path.read_text
    def guarded(self, *args, **kwargs):
        if self == path:
            raise PermissionError("unreadable")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", guarded)
    RoutingRuntime(RoutingPolicy.parse({"rules": [rule()]}), path)
    runtime = RoutingRuntime(RoutingPolicy.parse({"rules": [rule(mcp=True)]}), path,
                             process={"ROUTED_KEY": "parent"})
    assert runtime.summary()["rules"][0]["source"] == "process"
    with pytest.raises(PermissionError):
        RoutingRuntime(RoutingPolicy.parse({"rules": [rule(mcp=True, sources=["dotenv"])]}), path)


@pytest.mark.parametrize("policy", [
    {"rules": [rule(), rule()]}, {"credential_sources": []}, {"credential_sources": ["typo"]},
    {"rules": [rule("PATH")]}, {"rules": [rule("CODEX_HOME")]},
    {"rules": [rule("CONTROL_PLANE_API_KEY")]}, {"rules": [rule("TIANCHENG_WORKSPACE")]},
    {"rules": [rule(profiles=["*"])]}, {"rules": [rule(profiles=["same", "same"])]},
    {"rules": [{**rule(), "value": "never-allow-literal-secret"}]},
    {"rules": [{**rule(), "targets": {"mcp": "yes", "agent_profiles": []}}]},
    {"rules": [rule(sources=["process", "process"])]},
])
def test_invalid_rules_fail_closed(policy):
    with pytest.raises((ValueError, PermissionError)):
        RoutingPolicy.parse(policy)


def test_case_and_duplicate_dotenv_contract_is_platform_correct(tmp_path):
    policy = {"rules": [rule("KEY"), rule("key")]}
    if os.name == "nt":
        with pytest.raises(ValueError): RoutingPolicy.parse(policy)
    else:
        assert len(RoutingPolicy.parse(policy).rules) == 2
    path = tmp_path / "selected.env"
    path.write_text('ROUTED_KEY="first"\nROUTED_KEY=second\n')
    with pytest.raises(ValueError, match="Duplicate"):
        RoutingRuntime(RoutingPolicy.parse({"rules": [rule(mcp=True, sources=["dotenv"])]}), path)


def test_routing_merges_fields_replaces_rule_array_and_tracks_provenance(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/launcher.defaults.json").write_text(json.dumps({"environmentRouting": {
        "credential_sources": ["dotenv"], "rules": [rule("DEFAULT_KEY")]}}))
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"environmentRouting": {"rules": [rule(profiles=["selected"])]}}))
    traced = launcher_config_traced(tmp_path, local, {})
    assert traced.config["environmentRouting"]["credential_sources"] == ["dotenv"]
    assert len(traced.config["environmentRouting"]["rules"]) == 1
    assert traced.source_of(("environmentRouting", "rules")) == "local_config"
    assert traced.source_of(("environmentRouting", "credential_sources")) == "defaults"
    arguments = runtime_arguments(traced.config, local)
    assert json.loads(arguments[arguments.index("--environment-routing") + 1]) == traced.config["environmentRouting"]


def test_local_edit_diagnostics_backup_and_invalid_input_are_value_free(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"workspace": str(workspace), "unrelated": True}))
    monkeypatch.setenv("ROUTED_KEY", "synthetic-private-secret")
    before = local.read_bytes()
    state = edit_routing(tmp_path, local, "route-set", name="ROUTED_KEY", sources=["process"],
                         mcp=False, agent_profiles=["codex-default"])
    assert Path(str(local) + ".environment.bak").read_bytes() == before
    assert json.loads(local.read_text())["unrelated"] is True
    assert state["routing"]["rules"][0]["status"] == "available"
    assert "synthetic-private-secret" not in json.dumps(state)
    saved = local.read_bytes()
    with pytest.raises(ValueError):
        edit_routing(tmp_path, local, "route-set", name="ROUTED_KEY", sources=["invalid"])
    assert local.read_bytes() == saved
    assert edit_routing(tmp_path, local, "credential-sources", sources=["windows_user"])["routing"]["credential_sources"] == ["windows_user"]
    assert edit_routing(tmp_path, local, "route-remove", name="ROUTED_KEY")["routing"]["rules"] == []


def test_unreadable_source_diagnostic_is_unknown(tmp_path, monkeypatch):
    path = tmp_path / "selected.env"
    path.write_text("ROUTED_KEY=hidden")
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"envFile": str(path), "environmentRouting": {
        "rules": [rule(mcp=True, sources=["dotenv"])]}}))
    original = Path.read_text
    def guarded(self, *args, **kwargs):
        if self == path: raise PermissionError("do-not-echo")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", guarded)
    state = explain(tmp_path, local)
    assert state["routing"]["status"] == "unavailable"
    assert "do-not-echo" not in json.dumps(state)


def test_bootstrap_filters_before_service_construction_and_retains_agent_only(tmp_path, monkeypatch):
    from tiancheng_mcp import cli
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"workspace": str(tmp_path / "workspace"), "environmentRouting": {
        "rules": [rule(profiles=["selected"])]}}))
    monkeypatch.setenv("ROUTED_KEY", "private-parent-value")
    # Register undo before bootstrap removes the process entry.
    captured = {}
    class FakeService:
        execution_store = None
        def __init__(self, **kwargs):
            assert "ROUTED_KEY" not in os.environ
            kwargs["environment_runtime"].apply_agent(captured, "selected")
        def shutdown(self): pass
    class FakeServer:
        def run(self, **kwargs): pass
    monkeypatch.setattr(cli, "TianChengService", FakeService)
    monkeypatch.setattr(cli, "create_server", lambda _: FakeServer())
    cli.main(["--runtime-config", str(local), "--runtime-project-root", str(tmp_path)])
    assert captured == {"ROUTED_KEY": "private-parent-value"}


def test_direct_local_config_and_explicit_override_share_sources(tmp_path, monkeypatch):
    from tiancheng_mcp.environment_bootstrap import prepare
    path = tmp_path / "selected.env"
    path.write_text("ROUTED_KEY=dotenv-only\n")
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"envFile": str(path), "environmentRouting": {
        "credential_sources": ["dotenv"], "rules": [rule(mcp=True, sources=["dotenv"])]}}))
    monkeypatch.setenv("ROUTED_KEY", "parent-value")
    runtime = prepare(["--launcher-local-config", str(local)])
    assert runtime.env_file == path
    assert os.environ["ROUTED_KEY"] == "dotenv-only"
    assert runtime.process == {}  # process was not an allowed source.
    explicit = {"credential_sources": ["process"], "rules": [rule()]}
    runtime = prepare(["--launcher-local-config", str(local), "--environment-routing", json.dumps(explicit)])
    assert runtime.policy.credential_sources == ("process",)
    assert "ROUTED_KEY" not in os.environ


def test_bootstrap_error_and_help_do_not_read_or_echo_bad_source(tmp_path):
    local = tmp_path / "bad.json"
    local.write_text('{"environmentRouting":{"rules":"synthetic-private-secret"}}')
    command = [sys.executable, "-B", "-m", "tiancheng_mcp", "--launcher-local-config", str(local)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert "synthetic-private-secret" not in result.stdout + result.stderr
    assert "ValueError" in result.stderr
    result = subprocess.run([*command, "--help"], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0
    assert "--environment-routing" in result.stdout


def test_earlier_credential_source_does_not_read_unneeded_dotenv(workspace, tmp_path, monkeypatch):
    path = tmp_path / "unreadable.env"
    path.write_text("SELECTED_KEY=must-not-read")
    profile_path = tmp_path / "profiles.json"
    profile_path.write_text(json.dumps({"version": 2, "inherit_defaults": True, "profiles": [{"name": "selected", "provider": "codex",
        "provider_profile": "selected", "auth": {"mode": "env", "credential_env": "SELECTED_KEY"}}]}))
    monkeypatch.setattr(TianChengService, "_discover_exec_commands", lambda _: {"codex": [sys.executable]})
    monkeypatch.setenv("SELECTED_KEY", "earlier-process-source")
    original = Path.read_text
    def guarded(self, *args, **kwargs):
        if self == path: raise PermissionError("must not access")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", guarded)
    service = TianChengService(workspace, None, agent_profile_config_path=profile_path, agent_env_file=path)
    try:
        assert service._execution_environment(include_passthrough_env=False,
            profile_credential_env="SELECTED_KEY")["SELECTED_KEY"] == "earlier-process-source"
    finally:
        service.shutdown()


def test_bare_cli_reads_routing_from_default_local_file(tmp_path, monkeypatch):
    from tiancheng_mcp import environment_bootstrap
    monkeypatch.setattr(environment_bootstrap, "__file__", str(tmp_path / "src/tiancheng_mcp/environment_bootstrap.py"))
    config_home = tmp_path / "config-home"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    config_dir = tmp_path / "config" if os.name == "nt" else config_home / "tiancheng-mcp"
    config_dir.mkdir(parents=True)
    (config_dir / "launcher.local.json").write_text(json.dumps({"environmentRouting": {
        "rules": [rule(profiles=["codex-default"])]}}))
    monkeypatch.setenv("ROUTED_KEY", "default-local-secret")
    runtime = environment_bootstrap.prepare([])
    assert "ROUTED_KEY" not in os.environ
    child = {}
    runtime.apply_agent(child, "codex-default")
    assert child["ROUTED_KEY"] == "default-local-secret"


def test_configured_user_source_ignores_a_present_process_value(workspace, tmp_path, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_KEY", "wrong-process-source")
    monkeypatch.setattr(TianChengService, "_discover_exec_commands", lambda _: {})
    monkeypatch.setattr(TianChengService, "_discover_agent_only_commands", lambda _: {})
    runtime = RoutingRuntime(RoutingPolicy.parse({"credential_sources": ["windows_user"]}),
                             user_lookup=lambda name: "synthetic-user-value")
    service = TianChengService(workspace, None, environment_runtime=runtime)
    try:
        env = service._execution_environment(include_passthrough_env=False,
            profile_credential_env="SYNTHETIC_KEY", agent_profile="codex-default")
        assert env["SYNTHETIC_KEY"] == "synthetic-user-value"
    finally:
        service.shutdown()


def test_unknown_agent_target_is_diagnosed_and_rejected(workspace, tmp_path):
    runtime = RoutingRuntime(RoutingPolicy.parse({"rules": [rule(profiles=["typo"])]}), process={})
    with pytest.raises(ValueError, match="unregistered"):
        TianChengService(workspace, None, environment_runtime=runtime)
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"environmentRouting": runtime.policy.document()}))
    assert explain(tmp_path, local)["routing"]["unregistered_agent_profiles"] == ["typo"]


def test_real_agent_runs_only_receive_routes_for_the_selected_profile(workspace, tmp_path, monkeypatch):
    script = tmp_path / "fake_codex.py"
    script.write_text("""import json, os, sys
selected = sys.argv[sys.argv.index('-p') + 1] == 'selected'
assert ('ROUTED_KEY' in os.environ) == selected
if selected: assert os.environ['ROUTED_KEY'] == 'private-agent-value'
assert 'MCP_ONLY' not in os.environ
print(json.dumps({'type':'thread.started','thread_id':'synthetic'}), flush=True)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'checked'}}), flush=True)
""")
    monkeypatch.setattr(TianChengService, "_discover_exec_commands", lambda _: {"codex": [sys.executable, str(script)]})
    monkeypatch.setattr(TianChengService, "_discover_agent_only_commands", lambda _: {})
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({"version": 2, "inherit_defaults": False, "profiles": [
        {"name": n, "provider": "codex", "provider_profile": n,
         "auth": {"mode": "env", "credential_env": "ROUTED_KEY"}} for n in ("selected", "other")]}))
    runtime = RoutingRuntime(RoutingPolicy.parse({"rules": [rule(profiles=["selected"]),
        rule("MCP_ONLY", mcp=True)]}), process={"ROUTED_KEY": "private-agent-value", "MCP_ONLY": "mcp-secret"})
    service = TianChengService(workspace, None, allow_exec=True,
        agent_profile_config_path=path, environment_runtime=runtime, persistence_config={"enabled": False})
    try:
        for name in ("selected", "other"):
            session = service.agent_session_create(profile=name, sandbox="read-only")
            run = service.agent_run_start(session["session_id"], "synthetic")
            deadline = time.monotonic() + 10
            while True:
                state = service.agent_run_inspect(session["session_id"], run["run_id"])
                if state["state"] not in {"queued", "running"}: break
                assert time.monotonic() < deadline
                time.sleep(.02)
            assert state["state"] == "succeeded", state
        assert "private-agent-value" not in json.dumps(service.workspace_info()["environment_routing"])
        assert "ROUTED_KEY" not in service._execution_environment()
        assert "private-agent-value" in service._persistence_secrets
    finally:
        service.shutdown()
