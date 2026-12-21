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
from agent_runtime_fakes import _fake_agent_service


def test_configured_profiles_bind_only_their_own_dotenv_credential(
    monkeypatch, tmp_path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "IsolatedCodex"
    home.mkdir()
    config = tmp_path / "agent-profiles.json"
    config.write_text(
        json.dumps(
            {
                "version": 2,
                "inherit_defaults": True,
                "profiles": [
                    {
                        "name": "codex-default",
                        "provider": "codex",
                        "provider_profile": "example-provider",
                        "auth": {
                            "mode": "env",
                            "credential_env": "EXAMPLE_AGENT_KEY",
                        },
                    },
                    {
                        "name": "isolated-agent",
                        "provider": "codex",
                        "provider_profile": "isolated-agent",
                        "codex_home": str(home),
                        "auth": {
                            "mode": "env",
                            "credential_env": "ISOLATED_AGENT_KEY",
                        },
                    },
                    {
                        "name": "claude-default",
                        "provider": "claude-code",
                        "provider_profile": "local-default",
                        "auth": {"mode": "existing-login"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text(
        "CONTROL_PLANE_API_KEY=never-copy\n"
        "EXAMPLE_AGENT_KEY=pro-secret\n"
        "ISOLATED_AGENT_KEY=qing-secret\n",
        encoding="utf-8",
    )
    profile_config = load_agent_profile_definitions(config)
    assert profile_config.inherit_defaults is True
    assert [item["name"] for item in profile_config.profiles] == [
        "codex-default",
        "isolated-agent",
        "claude-default",
    ]
    monkeypatch.setattr(
        TianChengService, "_discover_exec_commands", lambda self: {"codex": [sys.executable]}
    )
    monkeypatch.setattr(
        TianChengService,
        "_discover_agent_only_commands",
        lambda self: {"claude": [sys.executable]},
    )
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(),
        enable_agent_catalog=False,
        agent_profile_config_path=config,
        agent_env_file=env_file,
    )
    try:
        isolated_agent = service.agent_profiles.get("isolated-agent")
        assert isolated_agent.provider_profile == "isolated-agent"
        qing_env = service._execution_environment(
            include_passthrough_env=False,
            profile_credential_env=isolated_agent.credential_env,
            runtime_home=("CODEX_HOME", isolated_agent.codex_home),
        )
        assert qing_env["ISOLATED_AGENT_KEY"] == "qing-secret"
        assert "EXAMPLE_AGENT_KEY" not in qing_env
        assert "CONTROL_PLANE_API_KEY" not in qing_env
        example_profile = service.agent_profiles.get("codex-default")
        pro_env = service._execution_environment(
            include_passthrough_env=False,
            profile_credential_env=example_profile.credential_env,
        )
        assert pro_env["EXAMPLE_AGENT_KEY"] == "pro-secret"
        assert "ISOLATED_AGENT_KEY" not in pro_env
        claude = service.agent_profiles.get("claude-default")
        assert claude.auth_mode == "existing-login"
        assert claude.credential_env is None
    finally:
        service.shutdown()



def test_missing_profile_config_falls_back_to_available_builtin_profiles(
    monkeypatch, tmp_path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        TianChengService,
        "_discover_exec_commands",
        lambda self: {"codex": [sys.executable]},
    )
    monkeypatch.setattr(
        TianChengService,
        "_discover_agent_only_commands",
        lambda self: {"claude": [sys.executable]},
    )
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(),
        enable_agent_catalog=False,
        agent_profile_config_path=tmp_path / "missing-agent-profiles.json",
    )
    try:
        assert service.agent_profiles.names() == (
            "claude-default",
            "codex-default",
        )
    finally:
        service.shutdown()



def test_agent_session_is_workspace_bound_and_closable(workspace, tmp_path) -> None:
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    if not service.agent_profiles.names():
        pytest.skip("Codex executable is unavailable")
    session = service.agent_session_create()
    assert session["profile"] == "codex-default"
    assert session["cwd"] == "."
    assert session["sandbox"] == "workspace-write"
    assert service.agent_session_inspect(session["session_id"])["closed"] is False
    with pytest.raises((ValueError, PermissionError)):
        service.agent_session_create(cwd="..")
    with pytest.raises((ValueError, PermissionError)):
        service.agent_session_create(cwd=str(tmp_path))
    closed = service.agent_session_close(session["session_id"])
    assert closed["closed"] is True
    with pytest.raises(PermissionError, match="closed"):
        service.agent_run_start(session["session_id"], "hello")



def test_isolated_agent_profile_freezes_and_injects_isolated_codex_home(monkeypatch) -> None:
    with tempfile.TemporaryDirectory(prefix="tc-agent-home-") as temporary:
        root = Path(temporary).resolve(strict=True)
        workspace = root / "workspace"
        home = workspace / "AgentHomes" / "IsolatedCodex"
        room = workspace / "Rooms" / "示例目录"
        home.mkdir(parents=True)
        room.mkdir(parents=True)
        script = root / "fake_codex_home.py"
        script.write_text(
            "import json, os\n"
            "assert os.environ.get('ISOLATED_AGENT_KEY') == 'fixture-user-key'\n"
            "print(json.dumps({'type':'thread.started','thread_id':'thr_home'}), flush=True)\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':os.environ.get('CODEX_HOME', '')}}), flush=True)\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("CODEX_HOME", str(root / "parent-codex-home"))
        monkeypatch.delenv("ISOLATED_AGENT_KEY", raising=False)
        requested_keys = []

        def fake_windows_user_credential(name: str) -> str:
            requested_keys.append(name)
            return "fixture-user-key"

        monkeypatch.setattr(
            TianChengService,
            "_windows_user_profile_credential",
            staticmethod(fake_windows_user_credential),
        )
        service = TianChengService(
            workspace,
            root / "audit",
            allow_exec=True,
            access_policy=AccessPolicy.default(workspace),
            agent_source_policy=AgentSourcePolicy.empty(),
            enable_agent_catalog=False,
        )
        service._exec_commands["codex"] = [sys.executable, str(script)]
        service.agent_profiles = AgentProfileRegistry(
            {"codex": [sys.executable, str(script)]},
            profile_definitions=(
                {
                    "name": "isolated-agent",
                    "provider": "codex",
                    "provider_profile": "isolated-agent",
                    "codex_home": str(home),
                    "credential_env": "ISOLATED_AGENT_KEY",
                },
            ),
        )
        try:
            info = service.workspace_info()
            assert "isolated-agent" in info["available_agent_profiles"]
            assert {
                "profile": "isolated-agent",
                "provider": "codex",
                "auth_mode": "env",
                "runtime_home_isolated": True,
                "windows_home_preflight": "none",
            } in info["agent_profile_metadata"]

            session = service.agent_session_create(
                profile="isolated-agent", cwd="Rooms/示例目录"
            )
            assert session["runtime_home_isolated"] is True
            assert "codex_home" not in session
            inspected = service.agent_session_inspect(session["session_id"])
            assert inspected["runtime_home_isolated"] is True
            assert "codex_home" not in inspected

            started = service.agent_run_start(session["session_id"], "wake up")
            assert started["runtime_context"]["windows_home_preflight"] == "not_requested"
            assert started["runtime_context"]["windows_home_preflight_policy"] == "none"
            completed = _wait_for_run(service, session["session_id"], started["run_id"])
            assert completed["state"] == "succeeded"
            assert requested_keys == ["ISOLATED_AGENT_KEY"]
            result = service.agent_run_result(session["session_id"], started["run_id"])
            assert Path(result["result"]).resolve() == home.resolve()
        finally:
            service.shutdown()



def test_isolated_codex_home_is_validated_at_create_and_each_run() -> None:
    with tempfile.TemporaryDirectory(prefix="tc-agent-home-policy-") as temporary:
        root = Path(temporary).resolve(strict=True)
        workspace = root / "workspace"
        home = workspace / "AgentHomes" / "IsolatedCodex"
        home.mkdir(parents=True)
        service = TianChengService(
            workspace,
            root / "audit",
            allow_exec=True,
            access_policy=AccessPolicy.default(workspace),
            agent_source_policy=AgentSourcePolicy.empty(),
            enable_agent_catalog=False,
        )
        service.agent_profiles = AgentProfileRegistry(
            ["codex"],
            profile_definitions=(
                {
                    "name": "isolated-agent",
                    "provider": "codex",
                    "provider_profile": "isolated-agent",
                    "codex_home": str(home),
                    "credential_env": "ISOLATED_AGENT_KEY",
                },
            ),
        )
        original = service.agent_profiles.get("isolated-agent")
        service.agent_profiles._profiles["isolated-agent"] = replace(
            original, codex_home=str(home)
        )
        try:
            session = service.agent_session_create(profile="isolated-agent")
            service.access_policy = AccessPolicy(
                workspace,
                [
                    AccessRule(path=workspace, mode="full"),
                    AccessRule(path=home, mode="deny"),
                ],
            )
            with pytest.raises(PermissionError):
                service.agent_run_start(session["session_id"], "must fail closed")

            sensitive = workspace / "secrets" / "IsolatedCodex"
            sensitive.mkdir(parents=True)
            service.access_policy = AccessPolicy.default(workspace)
            service.agent_profiles._profiles["isolated-agent"] = replace(
                original, codex_home=str(sensitive)
            )
            with pytest.raises(PermissionError, match="sensitive path component"):
                service.agent_session_create(profile="isolated-agent")

            service.agent_profiles._profiles["isolated-agent"] = replace(
                original, codex_home="relative-home"
            )
            with pytest.raises(ValueError, match="absolute path"):
                service.agent_session_create(profile="isolated-agent")

            service.agent_profiles._profiles["isolated-agent"] = replace(
                original, codex_home=str(workspace / "AgentHomes" / "missing")
            )
            with pytest.raises(FileNotFoundError, match="must already exist"):
                service.agent_session_create(profile="isolated-agent")
        finally:
            service.shutdown()



def test_agent_session_attaches_catalog_ref_and_reauthorizes_each_run(
    workspace, tmp_path
) -> None:
    codex_root = tmp_path / ".codex" / "sessions"
    rollout = codex_root / "2026" / "08" / "30" / "rollout-attached.jsonl"
    rollout.parent.mkdir(parents=True)
    session_meta = {
        "timestamp": "2026-08-30T10:00:00Z",
        "type": "session_meta",
        "payload": {"id": "thr_catalog_attach", "cwd": str(workspace)},
    }
    rollout.write_text(json.dumps(session_meta) + "\n", encoding="utf-8")
    policy = AgentSourcePolicy.from_payload(
        {
            "schema_version": 1,
            "sources": [
                {
                    "source_id": "src_codex_attach",
                    "provider": "codex",
                    "root": str(codex_root),
                    "mode": "catalog-read",
                }
            ],
        }
    )
    argument_log = tmp_path / "attach-arguments.jsonl"
    script = tmp_path / "fake_attach_codex.py"
    script_body = (
        "import json, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "with path.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(sys.argv[2:]) + '\\n')\n"
        "print(json.dumps({'type':'thread.started','thread_id':'thr_catalog_attach'}), flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}}), flush=True)\n"
    )
    script.write_text(script_body, encoding="utf-8")
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        agent_source_policy=policy,
        agent_catalog_path=tmp_path / "state" / "catalog.sqlite3",
    )
    service._exec_commands["codex"] = [
        sys.executable,
        str(script),
        str(argument_log),
    ]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    service.agent_catalog_refresh("src_codex_attach")
    record = service.agent_catalog_list(provider="codex")["conversations"][0]
    assert record["attachable"] is True
    with pytest.raises(FileNotFoundError):
        service.agent_session_attach("convref_" + ("0" * 32))
    with pytest.raises(ValueError, match="conversation_ref"):
        service.agent_session_attach("thr_catalog_attach")

    attached = service.agent_session_attach(record["conversation_ref"])
    assert attached["origin"] == "catalog"
    assert attached["conversation_ref"] == record["conversation_ref"]
    assert attached["native_session_id"] == "thr_catalog_attach"
    first = service.agent_run_start(attached["session_id"], "first")
    _wait_for_run(service, attached["session_id"], first["run_id"])

    with rollout.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {}}) + "\n")
    second = service.agent_run_start(attached["session_id"], "second")
    _wait_for_run(service, attached["session_id"], second["run_id"])
    calls = [
        json.loads(line)
        for line in argument_log.read_text(encoding="utf-8").splitlines()
    ]
    for call, prompt in zip(calls, ("first", "second"), strict=True):
        assert "--last" not in call
        resume_index = call.index("resume")
        assert call[resume_index : resume_index + 3] == [
            "resume",
            "thr_catalog_attach",
            prompt,
        ]

    script.write_text(
        script_body.replace("thr_catalog_attach'}", "thr_wrong_binding'}"),
        encoding="utf-8",
    )
    mismatch = service.agent_run_start(attached["session_id"], "mismatch")
    mismatch_result = _wait_for_run(
        service, attached["session_id"], mismatch["run_id"]
    )
    assert mismatch_result["state"] == "failed"
    assert "different native session id" in str(mismatch_result["error"])
    assert service.agent_session_inspect(attached["session_id"])[
        "native_session_id"
    ] == "thr_catalog_attach"

    disabled_policy = AgentSourcePolicy.from_payload(
        {
            "schema_version": 1,
            "sources": [
                {
                    "source_id": "src_codex_attach",
                    "provider": "codex",
                    "root": str(codex_root),
                    "mode": "catalog-read",
                    "enabled": False,
                }
            ],
        }
    )
    service.agent_source_policy = disabled_policy
    with pytest.raises(PermissionError, match="disabled"):
        service.agent_run_start(attached["session_id"], "disabled")
    service.agent_source_policy = policy

    preserved = rollout.with_suffix(".preserved")
    rollout.rename(preserved)
    rollout.write_text(json.dumps(session_meta) + "\n", encoding="utf-8")
    with pytest.raises(PermissionError, match="identity changed"):
        service.agent_run_start(attached["session_id"], "third")



def test_agent_session_attach_rejects_history_outside_workspace(
    workspace, tmp_path
) -> None:
    codex_root = tmp_path / ".codex" / "sessions"
    rollout = codex_root / "2026" / "08" / "30" / "rollout-external-cwd.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "thr_external_cwd",
                    "cwd": str(tmp_path / "outside-workspace"),
                },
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
                    "source_id": "src_codex_external",
                    "provider": "codex",
                    "root": str(codex_root),
                    "mode": "catalog-read",
                }
            ],
        }
    )
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        agent_source_policy=policy,
        agent_catalog_path=tmp_path / "state" / "catalog.sqlite3",
    )
    service._exec_commands["codex"] = [sys.executable, "unused.py"]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    service.agent_catalog_refresh("src_codex_external")
    record = service.agent_catalog_list(provider="codex")["conversations"][0]
    assert record["attachable"] is False
    with pytest.raises(PermissionError, match="not covered by the workspace"):
        service.agent_session_attach(record["conversation_ref"])



def test_agent_runs_inside_a_whitelisted_directory(workspace, tmp_path) -> None:
    outside = tmp_path / "external-project"
    outside.mkdir()
    policy = AccessPolicy(
        workspace,
        [
            AccessRule(path=Path(workspace), mode="full"),
            AccessRule(path=outside, mode="write"),
        ],
    )
    service = _fake_agent_service(workspace, tmp_path, policy)
    try:
        session = service.agent_session_create(
            profile="fake-default", cwd=str(outside), sandbox="workspace-write"
        )
        assert session["cwd_scope"] == "access-policy"
        assert Path(session["cwd_policy_root"]) == outside.resolve()

        started = service.agent_run_start(session["session_id"], "go")
        completed = _wait_for_run(service, session["session_id"], started["run_id"])
        assert completed["state"] == "succeeded"
        # The fake agent echoes its own cwd, proving the process really ran
        # outside the workspace rather than being silently redirected.
        result = service.agent_run_result(session["session_id"], started["run_id"])
        assert Path(result["result"]).resolve() == outside.resolve()
    finally:
        service.shutdown()



def test_agent_cwd_is_reauthorized_when_the_policy_is_reloaded(
    workspace, tmp_path
) -> None:
    outside = tmp_path / "external-project"
    outside.mkdir()
    allowed = AccessPolicy(
        workspace,
        [
            AccessRule(path=Path(workspace), mode="full"),
            AccessRule(path=outside, mode="write"),
        ],
    )
    service = _fake_agent_service(workspace, tmp_path, allowed)
    try:
        session = service.agent_session_create(
            profile="fake-default", cwd=str(outside), sandbox="workspace-write"
        )
        first = service.agent_run_start(session["session_id"], "before")
        assert _wait_for_run(service, session["session_id"], first["run_id"])[
            "state"
        ] == "succeeded"

        # Hot reload revokes the rule; the already-open session must not keep
        # working outside the workspace on its next run.
        service.access_policy = AccessPolicy(
            workspace, [AccessRule(path=Path(workspace), mode="full")]
        )
        with pytest.raises(PermissionError):
            service.agent_run_start(session["session_id"], "after")
    finally:
        service.shutdown()



def test_browse_rule_cannot_host_an_agent(workspace, tmp_path) -> None:
    outside = tmp_path / "browse-only"
    outside.mkdir()
    policy = AccessPolicy(
        workspace,
        [
            AccessRule(path=Path(workspace), mode="full"),
            AccessRule(path=outside, mode="browse"),
        ],
    )
    service = _fake_agent_service(workspace, tmp_path, policy)
    try:
        with pytest.raises(PermissionError):
            service.agent_session_create(
                profile="fake-default", cwd=str(outside), sandbox="read-only"
            )
    finally:
        service.shutdown()



def test_attach_resumes_history_from_a_whitelisted_directory(
    workspace, tmp_path
) -> None:
    """A conversation that ran outside TianCheng becomes attachable once the
    access policy covers its directory, and stops being attachable when the
    rule is withdrawn."""

    project = tmp_path / "external-project"
    project.mkdir()
    codex_root = tmp_path / ".codex" / "sessions"
    rollout = codex_root / "2026" / "08" / "30" / "rollout-whitelisted.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "thr_whitelisted", "cwd": str(project)},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    source_policy = AgentSourcePolicy.from_payload(
        {
            "schema_version": 1,
            "sources": [
                {
                    "source_id": "src_codex_wl",
                    "provider": "codex",
                    "root": str(codex_root),
                    "mode": "catalog-read",
                }
            ],
        }
    )
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        agent_source_policy=source_policy,
        agent_catalog_path=tmp_path / "state" / "catalog.sqlite3",
        access_policy=AccessPolicy(
            workspace,
            [
                AccessRule(path=Path(workspace), mode="full"),
                AccessRule(path=project, mode="write"),
            ],
        ),
    )
    try:
        service._exec_commands["codex"] = [sys.executable, "unused.py"]
        service.agent_profiles = AgentProfileRegistry(["codex"])
        service.agent_catalog_refresh("src_codex_wl")
        record = service.agent_catalog_list(provider="codex")["conversations"][0]
        assert record["cwd_scope"] == "access-policy"
        assert record["attachable"] is True
        # The absolute path must not travel to the caller.
        assert "cwd_absolute" not in record
        assert str(project) not in json.dumps(record, ensure_ascii=False)

        session = service.agent_session_attach(
            record["conversation_ref"], sandbox="workspace-write"
        )
        assert session["cwd_scope"] == "access-policy"
        assert session["native_session_id"] == "thr_whitelisted"

        # Withdrawing the rule must make the same conversation unusable.
        service.access_policy = AccessPolicy(
            workspace, [AccessRule(path=Path(workspace), mode="full")]
        )
        withdrawn = service.agent_catalog_list(provider="codex")["conversations"][0]
        assert withdrawn["attachable"] is False
        with pytest.raises(PermissionError):
            service.agent_session_attach(record["conversation_ref"])
    finally:
        service.shutdown()
