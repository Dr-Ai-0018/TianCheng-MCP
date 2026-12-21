"""AG6 session binding: one tc session per native conversation, one run at a time."""
from __future__ import annotations

import json
import sqlite3
import sys

import pytest

from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.agents import AgentProfileRegistry
from tiancheng_mcp.service import TianChengService

from agent_runtime_fakes import _FakeAdapter, _wait_for_run
from test_durable_agents import enabled, finished

NATIVE = "thr_bound_conversation"


def _catalog_service(workspace, tmp_path, *, persistence=False):
    root = tmp_path / ".codex" / "sessions"
    rollout = root / "2026" / "11" / "21" / "rollout-bound.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    if not rollout.exists():
        meta = {"timestamp": "2026-11-21T10:00:00Z", "type": "session_meta",
                "payload": {"id": NATIVE, "cwd": str(workspace)}}
        rollout.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    policy = AgentSourcePolicy.from_payload({"schema_version": 1, "sources": [
        {"source_id": "src_bound", "provider": "codex", "root": str(root), "mode": "catalog-read"}]})
    script = tmp_path / "fake_codex.py"
    # Like a real agent, each run appends to its own history file.
    script.write_text(
        f"import json, pathlib\npathlib.Path({str(rollout)!r}).open('a').write('{{}}\\n')\n"
        f"print(json.dumps({{'type':'thread.started','thread_id':'{NATIVE}'}}), flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}}), flush=True)\n",
        encoding="utf-8")
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True, agent_source_policy=policy,
                              agent_catalog_path=tmp_path / "state" / "catalog.sqlite3",
                              persistence_config={"enabled": persistence},
                              runtime_state_directory=tmp_path / "runtime")
    service._exec_commands["codex"] = [sys.executable, str(script)]
    service.agent_profiles = AgentProfileRegistry(["codex"])
    service.rollout = rollout
    return service


def _ref(service):
    service.agent_catalog_refresh("src_bound")
    return service.agent_catalog_list(provider="codex")["conversations"][0]["conversation_ref"]


def test_attaching_a_conversation_twice_returns_the_same_session(workspace, tmp_path):
    service = _catalog_service(workspace, tmp_path)
    ref = _ref(service)
    first = service.agent_session_attach(ref)
    again = service.agent_session_attach(ref)
    assert first["reused"] is False and again["reused"] is True
    assert again["session_id"] == first["session_id"]
    assert service.agent_session_list()["count"] == 1
    with pytest.raises(ValueError, match="already bound to session " + first["session_id"]):
        service.agent_session_attach(ref, sandbox="read-only")
    service.agent_session_close(first["session_id"])
    fresh = service.agent_session_attach(ref)
    assert fresh["reused"] is False and fresh["session_id"] != first["session_id"]


def test_attach_finds_the_session_tc_started_for_that_conversation(workspace, tmp_path):
    service = _catalog_service(workspace, tmp_path)
    created = service.agent_session_create("codex-default")["session_id"]
    run = service.agent_run_start(created, "hello")["run_id"]
    _wait_for_run(service, created, run)
    assert service.agent_session_inspect(created)["native_session_id"] == NATIVE
    attached = service.agent_session_attach(_ref(service))
    assert attached["reused"] is True and attached["session_id"] == created
    assert attached["origin"] == "catalog"  # from now on tc watches its history file
    with service.rollout.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {}}) + "\n")
    started = service.agent_run_start(created, "again")
    assert started["conversation_changed_outside"] is True
    assert _wait_for_run(service, created, started["run_id"])["state"] == "succeeded"


def test_attach_distinguishes_empty_options_from_omitted_options(workspace, tmp_path):
    service = _catalog_service(workspace, tmp_path)
    try:
        ref = _ref(service)
        session = service.agent_session_attach(ref, options={"enable": ["sample_feature"]})
        assert service.agent_session_attach(ref)["session_id"] == session["session_id"]
        with pytest.raises(ValueError, match="different settings"):
            service.agent_session_attach(ref, options={})
    finally:
        service.shutdown()


def test_attach_normalizes_saved_sequence_options(workspace, tmp_path):
    options = {"enable": ["sample_feature"]}
    first = _catalog_service(workspace, tmp_path, persistence=True)
    try:
        ref = _ref(first)
        session_id = first.agent_session_attach(ref, options=options)["session_id"]
    finally:
        first.shutdown()
    second = _catalog_service(workspace, tmp_path, persistence=True)
    try:
        attached = second.agent_session_attach(ref, options=options)
        assert attached["reused"] is True and attached["session_id"] == session_id
    finally:
        second.shutdown()


def test_saved_binding_is_found_after_restart(workspace, tmp_path):
    first = enabled(workspace, tmp_path)
    session = first.agent_session_create("fake-default")["session_id"]
    finished(first, session, first.agent_run_start(session, "one")["run_id"])
    first.shutdown()
    second = enabled(workspace, tmp_path)
    try:
        found = second.agent_sessions.bound_session("fake", "native_stable")
        assert found is not None and found.session_id == session
        second.agent_session_close(session)
        assert second.agent_sessions.bound_session("fake", "native_stable") is None
    finally:
        second.shutdown()


def test_one_running_run_per_conversation_even_across_sessions(workspace, tmp_path):
    script = tmp_path / "slow.py"
    script.write_text("import sys, time\nprint('SESSION:native_shared', flush=True)\n"
                      "time.sleep(30 if sys.argv[2] == 'slow' else 0)\nprint('MESSAGE:done', flush=True)\n",
                      encoding="utf-8")
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True)
    service.agent_profiles = AgentProfileRegistry({"fake-agent": [sys.executable, str(script)]},
                                                  adapters=[_FakeAdapter()])
    service._exec_commands["fake-agent"] = [sys.executable, str(script)]
    try:
        # Two sessions bound to one conversation, as records from before AG6 can be.
        one, two = (service.agent_session_create("fake-default")["session_id"] for _ in range(2))
        for session_id in (one, two):
            service.agent_sessions.get_agent_session(session_id).native_session_id = "native_shared"
        slow = service.agent_run_start(one, "slow")["run_id"]
        with pytest.raises(RuntimeError, match="already running " + slow):
            service.agent_run_start(two, "second")
        with pytest.raises(RuntimeError, match="already running " + slow):
            service.agent_run_start(one, "again")
        service.agent_run_cancel(one, slow)
        _wait_for_run(service, one, slow)
        quick = service.agent_run_start(two, "quick")["run_id"]
        assert _wait_for_run(service, two, quick)["state"] == "succeeded"
    finally:
        service.shutdown()


def test_run_warns_when_the_conversation_changed_outside_tc(workspace, tmp_path):
    service = _catalog_service(workspace, tmp_path)
    ref = _ref(service)
    session = service.agent_session_attach(ref)["session_id"]

    def run(prompt):
        started = service.agent_run_start(session, prompt)
        return started, _wait_for_run(service, session, started["run_id"])

    for prompt in ("first", "second"):  # tc's own appends are not outside changes
        started, done = run(prompt)
        assert "conversation_changed_outside" not in started and done["state"] == "succeeded"
    with service.rollout.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {}}) + "\n")
    assert service.agent_session_attach(ref)["conversation_changed_outside"] is True
    started, _ = run("third")
    assert started["conversation_changed_outside"] is True and "outside tc" in started["warning"]
    assert service.agent_run_inspect(session, started["run_id"])["conversation_changed_outside"] is True
    started, _ = run("fourth")
    assert "conversation_changed_outside" not in started


def test_conversation_warning_survives_restart(workspace, tmp_path):
    first = _catalog_service(workspace, tmp_path, persistence=True)
    try:
        session = first.agent_session_attach(_ref(first))["session_id"]
        with first.rollout.open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        started = first.agent_run_start(session, "hello")
        run = started["run_id"]
        result = finished(first, session, run)
        assert result["conversation_changed_outside"] is True
    finally:
        first.shutdown()
    second = _catalog_service(workspace, tmp_path, persistence=True)
    try:
        historical = second.agent_run_result(session, run)
        assert historical["historical"] and historical["result"] == "ok"
        assert historical["conversation_changed_outside"] is True
        assert historical["warning"] == result["warning"]
    finally:
        second.shutdown()


def test_conversation_mark_sqlite_failure_still_retires_and_saves_run(workspace, tmp_path, monkeypatch):
    first = _catalog_service(workspace, tmp_path, persistence=True)
    calls = []

    def unavailable(policy, ref):
        calls.append(ref)
        raise sqlite3.OperationalError("database unavailable")

    try:
        ref = _ref(first)
        session = first.agent_session_attach(ref)["session_id"]
        monkeypatch.setattr(first.agent_catalog, "conversation_mark", unavailable)
        run = first.agent_run_start(session, "hello")["run_id"]
        result = finished(first, session, run)
        assert result["state"] == "succeeded" and result["result"] == "ok"
        assert calls == [ref]
        process_id = first.agent_sessions.get_agent_session(session).runs[run].process_id
        with pytest.raises(FileNotFoundError):
            first.processes.get(process_id)
    finally:
        first.shutdown()
    second = _catalog_service(workspace, tmp_path, persistence=True)
    try:
        historical = second.agent_run_result(session, run)
        assert historical["historical"] and historical["result"] == "ok"
    finally:
        second.shutdown()
