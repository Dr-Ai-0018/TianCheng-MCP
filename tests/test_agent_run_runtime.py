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


def test_agent_runtime_uses_registered_adapter_and_provider_binding(
    workspace, tmp_path
) -> None:
    script = tmp_path / "fake_agent.py"
    script.write_text(
        "import sys\n"
        "native_id = sys.argv[1]\n"
        "if native_id == 'new':\n"
        "    native_id = 'native_fake_1'\n"
        "print('SESSION:' + native_id, flush=True)\n"
        "print('MESSAGE:' + sys.argv[2], flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["fake-agent"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(
        service._exec_commands, adapters=(_FakeAdapter(),)
    )
    assert service.workspace_info()["available_agent_providers"][0]["provider"] == "fake"

    session = service.agent_session_create(profile="fake-default")
    assert session["provider"] == "fake"
    assert session["native_session_id"] is None
    assert "thread_id" not in session
    first = service.agent_run_start(session["session_id"], "first")
    completed = _wait_for_run(service, session["session_id"], first["run_id"])
    assert completed["provider"] == "fake"
    assert completed["native_session_id"] == "native_fake_1"
    assert completed["native_session_id"] == "native_fake_1"
    assert "thread_id" not in completed
    result = service.agent_run_result(session["session_id"], first["run_id"])
    assert result["result"] == "first"

    second = service.agent_run_start(session["session_id"], "second")
    _wait_for_run(service, session["session_id"], second["run_id"])
    assert service.agent_run_result(session["session_id"], second["run_id"])[
        "result"
    ] == "second"

    state = service._get_agent_session(session["session_id"])
    state.provider = "codex"
    with pytest.raises(RuntimeError, match="provider binding"):
        service.agent_run_start(session["session_id"], "must fail closed")



@pytest.mark.parametrize(
    ("mode", "requested", "expected"),
    [
        ("off", True, False),
        ("selective", False, False),
        ("selective", True, True),
        ("always", False, True),
    ],
)
def test_agent_session_proxy_policy_reaches_only_selected_children(
    workspace, tmp_path, mode: str, requested: bool, expected: bool
) -> None:
    script = tmp_path / "proxy_agent.py"
    script.write_text(
        "import os,sys\n"
        "print('SESSION:native_proxy_test', flush=True)\n"
        "print('MESSAGE:' + str(os.environ.get('HTTP_PROXY')), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(
        workspace,
        tmp_path / "audit",
        allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.empty(),
        enable_agent_catalog=False,
        agent_proxy_mode=mode,
        agent_proxy_environment={"HTTP_PROXY": "http://proxy.test:8000"},
    )
    try:
        service._exec_commands["fake-agent"] = [sys.executable, str(script)]
        service.agent_profiles = AgentProfileRegistry(
            service._exec_commands, adapters=(_FakeAdapter(),)
        )
        created = service.agent_session_create(profile="fake-default", use_proxy=requested)
        assert created["proxy_enabled"] is expected
        started = service.agent_run_start(created["session_id"], "check")
        _wait_for_run(service, created["session_id"], started["run_id"])
        result = service.agent_run_result(created["session_id"], started["run_id"])
        assert result["result"] == (
            "http://proxy.test:8000" if expected else "None"
        )
    finally:
        service.shutdown()



def test_agent_runtime_rejects_adapter_executable_prefix_changes(
    workspace, tmp_path
) -> None:
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["fake-agent"] = [sys.executable, "missing-fake-agent.py"]
    service.agent_profiles = AgentProfileRegistry(
        service._exec_commands, adapters=(_BadPrefixAdapter(),)
    )
    session = service.agent_session_create(profile="fake-default")
    with pytest.raises(RuntimeError, match="invalid executable prefix"):
        service.agent_run_start(session["session_id"], "must not launch")
    assert service.processes.records == {}



def test_prepared_process_entrypoint_revalidates_prefix_and_workspace(
    workspace, tmp_path
) -> None:
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    prefix = service._exec_commands["python"]
    with pytest.raises(PermissionError, match="registered executable"):
        service._start_managed_process_prepared(
            "python",
            [sys.executable + ".replaced", "-V"],
            workspace,
            max_runtime_seconds=10,
            output_limit_bytes=4096,
        )
    # An external cwd now goes through explicit exec authorization. A path
    # outside every approved rule must still fail before consuming a slot.
    with pytest.raises(PermissionError, match="No enabled rule"):
        service._start_managed_process_prepared(
            "python",
            [*prefix, "-V"],
            tmp_path,
            max_runtime_seconds=10,
            output_limit_bytes=4096,
        )
    assert service.processes.slots.active_count == 0
    assert service.processes.records == {}
    service.shutdown()



def test_agent_run_mvp_returns_and_pages_normalized_events(workspace, tmp_path) -> None:
    script = tmp_path / "fake_codex.py"
    script.write_text(
        "import json; print(json.dumps({'type':'thread.started','thread_id':'thr_fake'}), flush=True); "
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'完成'}}), flush=True)",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    session = service.agent_session_create()
    started = service.agent_run_start(session["session_id"], "say hello")
    deadline = time.monotonic() + 5
    page = None
    while time.monotonic() < deadline:
        page = service.agent_run_events(session["session_id"], started["run_id"])
        if page["state"] in {"succeeded", "failed"}:
            break
        time.sleep(0.05)
    assert page is not None
    assert page["state"] == "succeeded"
    assert page["native_session_id"] == "thr_fake"
    assert "thread_id" not in page
    assert [event["type"] for event in page["events"]] == [
        "thread_started",
        "agent_message",
        "completed",
    ]
    assert page["events"][1]["data"]["text"] == "完成"
    inspected = service.agent_run_inspect(session["session_id"], started["run_id"])
    assert inspected["result_ready"] is True
    assert inspected["has_result"] is True
    result = service.agent_run_result(session["session_id"], started["run_id"], max_bytes=3)
    assert result["result"] == "完"
    assert result["truncated"] is True



def test_agent_run_receives_immediate_stdin_eof(workspace, tmp_path) -> None:
    """Codex exec must not wait for an open managed-process stdin pipe."""

    script = tmp_path / "fake_codex_stdin.py"
    script.write_text(
        "import json, sys\n"
        "extra = sys.stdin.read()\n"
        "print(json.dumps({'type':'thread.started','thread_id':'thr_eof'}), flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':extra or 'eof'}}), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(["codex"])

    session = service.agent_session_create()
    started = service.agent_run_start(session["session_id"], "say hello")
    completed = _wait_for_run(service, session["session_id"], started["run_id"])

    assert completed["state"] == "succeeded"
    assert service.agent_run_result(session["session_id"], started["run_id"])[
        "result"
    ] == "eof"
    assert "process_id" not in started
    process = service.processes.status(
        service._get_agent_run(session["session_id"], started["run_id"])[1].process_id
    )
    assert process["stdin_closed"] is True
    assert process["resources_released"] is True



def test_agent_run_resumes_only_its_bound_thread(workspace, tmp_path) -> None:
    script = tmp_path / "fake_resume_codex.py"
    argument_log = tmp_path / "arguments.jsonl"
    script.write_text(
        "import json, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "with path.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(sys.argv[2:]) + '\\n')\n"
        "if 'resume' not in sys.argv:\n"
        "    print(json.dumps({'type':'thread.started','thread_id':'thr_resume'}), flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}}), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script), str(argument_log)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    session = service.agent_session_create()
    first = service.agent_run_start(session["session_id"], "first")
    _wait_for_run(service, session["session_id"], first["run_id"])
    second = service.agent_run_start(session["session_id"], "second")
    _wait_for_run(service, session["session_id"], second["run_id"])

    calls = [json.loads(line) for line in argument_log.read_text(encoding="utf-8").splitlines()]
    assert "resume" not in calls[0]
    resume_index = calls[1].index("resume")
    assert calls[1][resume_index : resume_index + 3] == ["resume", "thr_resume", "second"]



def test_codex_run_fork_and_review_update_the_managed_binding(workspace, tmp_path) -> None:
    script = tmp_path / "fake_codex_actions.py"
    argument_log = tmp_path / "codex-actions.jsonl"
    script.write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[2:]\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "with path.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(args) + '\\n')\n"
        "thread_id = 'thr_reviewed' if 'review' in args else "
        "('thr_forked' if 'fork' in args else 'thr_base')\n"
        "print(json.dumps({'type':'thread.started','thread_id':thread_id}), flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}}), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script), str(argument_log)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    session = service.agent_session_create()

    created = service.agent_run_start(session["session_id"], "create")
    _wait_for_run(service, session["session_id"], created["run_id"])
    forked = service.agent_run_start(
        session["session_id"], "", {"model": "gpt-5.6-sol"}, "fork"
    )
    _wait_for_run(service, session["session_id"], forked["run_id"])
    reviewed = service.agent_run_start(
        session["session_id"],
        "focus on races",
        {"review_base": "main", "review_title": "Concurrency"},
        "review",
    )
    _wait_for_run(service, session["session_id"], reviewed["run_id"])

    calls = [
        json.loads(line)
        for line in argument_log.read_text(encoding="utf-8").splitlines()
    ]
    fork_index = calls[1].index("fork")
    assert calls[1][fork_index:] == ["fork", "thr_base"]
    review_index = calls[2].index("review")
    assert calls[2][review_index:] == [
        "review",
        "--base",
        "main",
        "--title",
        "Concurrency",
        "focus on races",
    ]
    inspected = service.agent_session_inspect(session["session_id"])
    assert inspected["native_session_id"] == "thr_reviewed"
    assert reviewed["run_action"] == "review"
    assert reviewed["codex_action"] == "review"  # deprecated output alias
    assert reviewed["options"]["review_base_configured"] is True

    ephemeral_session = service.agent_session_create()
    ephemeral = service.agent_run_start(
        ephemeral_session["session_id"],
        "one shot",
        {"ephemeral": True},
    )
    _wait_for_run(
        service, ephemeral_session["session_id"], ephemeral["run_id"]
    )
    assert service.agent_session_inspect(ephemeral_session["session_id"])[
        "native_session_id"
    ] is None



def test_codex_session_defaults_run_overrides_paths_and_route_environment(
    workspace, tmp_path
) -> None:
    image = workspace / "input.png"
    schema = workspace / "schema.json"
    extra = workspace / "extra"
    image.write_bytes(b"fixture")
    schema.write_text('{"type":"object"}', encoding="utf-8")
    extra.mkdir()
    argument_log = tmp_path / "codex-options.jsonl"
    script = tmp_path / "fake_codex_options.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "with path.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps({'args': sys.argv[2:], 'route': os.environ.get('AWZ_ROUTE')}) + '\\n')\n"
        "print(json.dumps({'type':'thread.started','thread_id':'thr_options'}), flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}}), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script), str(argument_log)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    session = service.agent_session_create(
        sandbox="workspace-write",
        options={
            "model": "gpt-5.6-sol",
            "route": "primary",
            "images": ["input.png"],
            "add_dirs": ["extra"],
            "output_schema": "schema.json",
            "output_last_message": "last.txt",
        },
    )
    assert session["options"] == session["codex_defaults"] == {
        "model": "gpt-5.6-sol",
        "route_configured": True,
        "images_count": 1,
        "add_dirs_count": 1,
        "output_schema_configured": True,
        "output_last_message_configured": True,
    }

    first = service.agent_run_start(
        session["session_id"],
        "first",
        {"model": "gpt-5.6-luna", "reasoning_effort": "max"},
    )
    _wait_for_run(service, session["session_id"], first["run_id"])
    assert first["options"]["model"] == "gpt-5.6-luna"
    assert first["options"]["reasoning_effort"] == "max"
    inspected = service.agent_run_inspect(session["session_id"], first["run_id"])
    assert inspected["options"] == first["options"] == inspected["codex_options"]

    second = service.agent_run_start(
        session["session_id"],
        "second",
        {"route": None, "model": "gpt-5.6-terra"},
    )
    _wait_for_run(service, session["session_id"], second["run_id"])

    calls = [
        json.loads(line)
        for line in argument_log.read_text(encoding="utf-8").splitlines()
    ]
    assert calls[0]["route"] == "primary"
    assert calls[1]["route"] is None
    assert calls[0]["args"][calls[0]["args"].index("-m") + 1] == "gpt-5.6-luna"
    assert calls[1]["args"][calls[1]["args"].index("-m") + 1] == "gpt-5.6-terra"
    assert str(image.resolve()) in calls[0]["args"]
    assert str(schema.resolve()) in calls[0]["args"]
    assert str(extra.resolve()) in calls[0]["args"]
    assert str((workspace / "last.txt").resolve()) in calls[0]["args"]



def test_codex_option_paths_reject_escape_and_claude_options(workspace, tmp_path) -> None:
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, "fake-codex.py"]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    with pytest.raises((PermissionError, WorkspaceSecurityError)):
        service.agent_session_create(options={"images": ["../secret.png"]})
    with pytest.raises(ValueError, match="per-run"):
        service.agent_session_create(
            options={"review_uncommitted": True}
        )

    claude = TianChengService(workspace, tmp_path / "claude-audit", allow_exec=False)
    claude.agent_profiles = AgentProfileRegistry(
        {"claude": [sys.executable]}, adapters=(ClaudeCodeAdapter(),)
    )
    with pytest.raises(ValueError, match="Unknown Claude Code option fields: route"):
        claude.agent_session_create(
            profile="claude-default",
            options={"model": "opus", "route": "x"},
        )



def test_agent_events_wait_and_retention_cursor_gap(workspace, tmp_path, monkeypatch) -> None:
    ready = workspace / "child-ready"
    release = workspace / "emit-event"
    script = tmp_path / "fake_delayed_codex.py"
    script.write_text(
        "import json, time\nfrom pathlib import Path\n"
        f"Path({str(ready)!r}).touch()\n"
        "deadline = time.monotonic() + 15\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    if time.monotonic() >= deadline: raise SystemExit(7)\n"
        "    time.sleep(0.01)\n"
        "print(json.dumps({'type':'thread.started','thread_id':'thr_wait'}), flush=True)\n",
        encoding="utf-8",
    )
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    session = service.agent_session_create()
    started = service.agent_run_start(session["session_id"], "wait")
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "synthetic child did not finish startup"
        assert service.agent_run_events(session["session_id"], started["run_id"])["events"] == []
        # Release the real child only after the long poll has refreshed its
        # state.  OS/interpreter startup is separate from the event wait.
        polling = threading.Event()
        refresh = service._refresh_agent_run

        def refreshed(*args):
            status = refresh(*args)
            polling.set()
            return status

        monkeypatch.setattr(service, "_refresh_agent_run", refreshed)

        def emit():
            if polling.wait(10):
                release.touch()

        emitter = threading.Thread(target=emit)
        emitter.start()
        try:
            page = service.agent_run_events(
                session["session_id"], started["run_id"], after_seq=0, wait_ms=10_000
            )
            assert page["events"] and page["events"][0]["type"] == "thread_started"
        finally:
            polling.set()
            emitter.join(timeout=10)
            assert not emitter.is_alive()
    finally:
        service.agent_session_close(session["session_id"])
    with pytest.raises(ValueError, match="wait_ms"):
        service.agent_run_events(
            session["session_id"], started["run_id"], wait_ms=10_001
        )

    retained = AgentRunState("run_" + "a" * 32, "sess_" + "b" * 32, "c" * 32)
    for index in range(MAX_AGENT_EVENTS + 5):
        TianChengService._append_agent_event(
            retained,
            retained.parser.synthetic_event("status", f"event {index}"),
        )
    assert len(retained.events) == MAX_AGENT_EVENTS
    assert retained.events[0].seq == 5



def test_agent_cancel_timeout_and_shutdown_are_distinct(workspace, tmp_path) -> None:
    script = tmp_path / "fake_sleep_codex.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")

    cancel_service = TianChengService(workspace, tmp_path / "audit-cancel", allow_exec=True)
    cancel_service._exec_commands["codex"] = [sys.executable, str(script)]
    cancel_service.agent_profiles = AgentProfileRegistry(["codex"])
    cancel_session = cancel_service.agent_session_create()
    cancel_run = cancel_service.agent_run_start(cancel_session["session_id"], "cancel")
    assert cancel_run["max_runtime_seconds"] == 3600
    assert "process_id" not in cancel_run
    agent_process_id = cancel_service._get_agent_run(
        cancel_session["session_id"], cancel_run["run_id"]
    )[1].process_id
    assert cancel_service.list_processes()["count"] == 0
    for operation in (
        lambda: cancel_service.process_status(agent_process_id),
        lambda: cancel_service.process_output(agent_process_id),
        lambda: cancel_service.process_input(agent_process_id, "secret"),
        lambda: cancel_service.stop_process(agent_process_id, force=True),
    ):
        with pytest.raises(PermissionError, match="agent_run"):
            operation()
    assert cancel_service.agent_run_inspect(
        cancel_session["session_id"], cancel_run["run_id"]
    )["state"] == "running"
    assert "process_id" not in cancel_service.agent_run_inspect(
        cancel_session["session_id"], cancel_run["run_id"]
    )
    with pytest.raises(RuntimeError, match="already running"):
        cancel_service.agent_run_start(cancel_session["session_id"], "overlap")
    cancelled = cancel_service.agent_run_cancel(
        cancel_session["session_id"], cancel_run["run_id"], "EXAMPLE_AGENT_KEY=hidden"
    )
    assert cancelled["state"] == "cancelled"
    assert "hidden" not in cancelled["reason"]

    timeout_service = TianChengService(workspace, tmp_path / "audit-timeout", allow_exec=True)
    timeout_service._exec_commands["codex"] = [sys.executable, str(script)]
    timeout_service.agent_profiles = AgentProfileRegistry(["codex"])
    timeout_session = timeout_service.agent_session_create()
    timeout_run = timeout_service.agent_run_start(
        timeout_session["session_id"], "timeout", max_runtime_seconds=1
    )
    assert timeout_run["max_runtime_seconds"] == 1
    timed_out = _wait_for_run(
        timeout_service, timeout_session["session_id"], timeout_run["run_id"], timeout=5
    )
    assert timed_out["state"] == "timed_out"
    assert timed_out["max_runtime_seconds"] == 1

    limit_session = timeout_service.agent_session_create()
    with pytest.raises(ValueError, match="between 1 and 10800"):
        timeout_service.agent_run_start(
            limit_session["session_id"], "too long", max_runtime_seconds=10_801
        )

    shutdown_service = TianChengService(workspace, tmp_path / "audit-shutdown", allow_exec=True)
    shutdown_service._exec_commands["codex"] = [sys.executable, str(script)]
    shutdown_service.agent_profiles = AgentProfileRegistry(["codex"])
    shutdown_session = shutdown_service.agent_session_create()
    shutdown_run = shutdown_service.agent_run_start(shutdown_session["session_id"], "shutdown")
    shutdown_service.shutdown()
    assert shutdown_service.agent_session_inspect(shutdown_session["session_id"])["closed"] is True
    stopped = shutdown_service.agent_run_inspect(
        shutdown_session["session_id"], shutdown_run["run_id"]
    )
    assert stopped["state"] == "aborted_on_shutdown"
    assert shutdown_service.processes.status(
        shutdown_service._get_agent_run(
            shutdown_session["session_id"], shutdown_run["run_id"]
        )[1].process_id
    )["running"] is False



@pytest.mark.parametrize("shared_native_id", [False, True])
def test_agent_session_serializes_concurrent_starts(
    workspace, tmp_path, monkeypatch, shared_native_id,
) -> None:
    script = tmp_path / "fake_concurrent_codex.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service._exec_commands["codex"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    first_session = second_session = service.agent_session_create()["session_id"]
    if shared_native_id:
        second_session = service.agent_session_create()["session_id"]
        for session_id in (first_session, second_session):
            service.agent_sessions.get_agent_session(session_id).native_session_id = "native_shared"

    original_start = service._start_managed_process_prepared
    entered = threading.Event()
    release = threading.Event()

    def delayed_start(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_start(*args, **kwargs)

    monkeypatch.setattr(service, "_start_managed_process_prepared", delayed_start)
    outcomes: list[object] = []

    def start(session_id: str, prompt: str) -> None:
        try:
            outcomes.append(service.agent_run_start(session_id, prompt))
        except Exception as exc:  # the second caller must receive the active-run error
            outcomes.append(exc)

    first = threading.Thread(target=start, args=(first_session, "first"))
    second = threading.Thread(target=start, args=(second_session, "second"))
    try:
        first.start()
        assert entered.wait(5)
        second.start()
        time.sleep(0.1)
        assert second.is_alive()
        release.set()
        first.join(timeout=10)
        second.join(timeout=10)
        assert not first.is_alive() and not second.is_alive()

        started, = [item for item in outcomes if isinstance(item, dict)]
        error, = [item for item in outcomes if isinstance(item, Exception)]
        assert isinstance(error, RuntimeError)
        assert "already running " + started["run_id"] in str(error)
    finally:
        release.set()
        service.shutdown()
