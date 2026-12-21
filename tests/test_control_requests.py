"""Read-only /requests: history rows mapped to RequestSummary, keyset paging and the store boundary."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import base64
import http.client
import json
from pathlib import Path
import re
import threading
from types import SimpleNamespace
import uuid

import pytest

from tiancheng_mcp import environment_admin, execution_paths, runtime_admin, runtime_state
from tiancheng_mcp.control_api import contract, request_history, request_merge, schemas
from tiancheng_mcp.control_api.environment_probe import EnvironmentProbe
from tiancheng_mcp.control_api.read_model import HistoryUnavailable, ReadModel
from tiancheng_mcp.control_api.server import ControlPlane
from tiancheng_mcp.runtime_query import RuntimeQuery
from tiancheng_mcp.runtime_state import PersistenceSettings, RuntimeStore

REPO = Path(__file__).resolve().parents[1]
KEY_V3 = (1761438510.123456, "run", "run_" + "a" * 32, True, 10, "a" * 64, "c" * 32, 3, "b" * 64, 1761438511.0, 7)
SECRET_COMMAND = "deploy --token sk-live-should-never-leave"
SECRET_PROMPT = "summarise the confidential roadmap"


@pytest.fixture
def install(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "install"
    (root / "config").mkdir(parents=True)
    (root / "config" / "launcher.defaults.json").write_bytes((REPO / "config" / "launcher.defaults.json").read_bytes())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = tmp_path / "tunnel-client.exe"
    client.write_bytes(b"")
    return {"root": root, "local": root / "config" / "launcher.local.json", "workspace": workspace,
            "client": client, "history": tmp_path / "history"}


def _configure(install: dict[str, Path], persistence: dict | None = None, *, records_off: bool = False) -> ReadModel:
    document = {"workspace": str(install["workspace"]), "tunnelClient": str(install["client"]),
                "runtimeStateDirectory": str(install["history"])}
    if records_off:
        document["observability"] = {"mode": "off"}
    if persistence is not None:
        document["persistence"] = persistence
    install["local"].write_text(json.dumps(document), encoding="utf-8")
    return ReadModel(install["root"], install["local"], platform="windows", state_dir=install["root"] / "state",
                     environ={}, clock=lambda: datetime.now(timezone.utc).timestamp(),
                     environment=EnvironmentProbe("windows", which=lambda name: None))


def _owner(install: dict[str, Path], **settings) -> RuntimeStore:
    return RuntimeStore(install["history"], install["workspace"], PersistenceSettings(enabled=True, **settings))


def _hex() -> str:
    return uuid.uuid4().hex


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _job(store: RuntimeStore, state: str = "succeeded", *, body: dict | None = None, **status) -> str:
    job_id, now = f"job_{_hex()}", datetime.now(timezone.utc).timestamp()
    values = {"job_id": job_id, "operation": "image_read", "state": state, "cancel_requested": False,
              "created_at": now - 3, "started_at": now - 2, "finished_at": now - 1, "duration_ms": 1000.0,
              "result_available": body is not None, "error": None, **status}
    store.put("job", job_id, {"operation": "image_read", "state": state, "status": values, "authority": {}},
              body, state=state)
    return job_id


def _run(store: RuntimeStore, state: str = "running", provider: str = "codex") -> tuple[str, str]:
    session_id, run_id, now = f"sess_{_hex()}", f"run_{_hex()}", datetime.now(timezone.utc).timestamp()
    store.put("session", session_id, {"provider": provider, "session_id": session_id}, state="active")
    store.put("run", run_id, {"session_id": session_id, "state": state, "created_epoch": now - 5,
                              "ended_epoch": None, "invocation_summary": SECRET_PROMPT, "authority": {}},
              parent=session_id, state=state)
    return session_id, run_id


def _process(store: RuntimeStore, state: str = "exited", exit_code: int | None = 1, pid: int | None = 4321) -> str:
    process_id, now = _hex(), datetime.now(timezone.utc).timestamp()
    status = {"process_id": process_id, "command": SECRET_COMMAND, "cwd": "<workspace>", "state": state, "pid": pid,
              "running": state == "running", "exit_code": exit_code, "started_at": _iso(now - 4),
              "ended_at": None if state == "running" else _iso(now - 2)}
    store.put("process", process_id, {"owner": "process", "status": status, "authority": {}},
              {"stdout": SECRET_COMMAND, "stderr": ""}, state="running" if state == "running" else state)
    return process_id


def _page(model: ReadModel, **query) -> dict:
    data = model.requests(model.snapshot(), **query)
    assert schemas.validate("RequestPage", data) == []
    return data


# ---------------------------------------------------------------- mapping

def test_agent_run_label_comes_from_the_provider_registry(install) -> None:
    store = _owner(install)
    try:
        for provider in ("claude-code", "pi", "agy", "unknown-agent"):
            _run(store, provider=provider)
    finally:
        store.close()
    labels = sorted((item["agent_label"] or "-", item["title"])
                    for item in _page(_configure(install, {"enabled": True}))["items"])
    assert labels == [("-", "Agent 运行"), ("Claude", "Agent 运行（Claude）"),
                      ("Pi", "Agent 运行（Pi）"), ("agy", "Agent 运行（agy）")]


def test_each_stored_kind_maps_to_a_valid_summary(install) -> None:
    store = _owner(install)
    try:
        job = _job(store, body={"result": {"ok": True}})
        session, run = _run(store)
        process = _process(store, exit_code=2)
    finally:
        store.close()
    items = {item["kind"]: item for item in _page(_configure(install, {"enabled": True}))["items"]}
    assert set(items) == {"job", "agent_run", "process"}
    assert items["job"] == {**items["job"], "request_id": contract.request_id_for("job", job), "job_id": job,
                            "tool": "image_read", "title": "任务：image_read", "state": "completed",
                            "state_reason": None, "result_availability": "available", "duration_ms": 1000}
    assert items["agent_run"] == {**items["agent_run"], "run_id": run, "session_id": session, "tool": "agent_run",
                                  "title": "Agent 运行（Codex）", "agent_label": "Codex", "state": "running",
                                  "finished_at": None, "result_availability": "pending"}
    assert items["process"] == {**items["process"], "process_id": process, "tool": "process_start",
                                "title": "本机进程", "state": "failed", "state_reason": "exit_code_nonzero",
                                "result_availability": "available", "duration_ms": 2000}
    for item in items.values():
        # What the store does not record is null, never inferred.
        assert (item["origin"], item["caller_label"], item["invocation_id"], item["generation"]) == (
            "unknown", None, None, None)
        assert item["needs_approval"] is False


def test_commands_prompts_and_results_never_leave_the_store(install) -> None:
    store = _owner(install)
    try:
        _run(store)
        process = _process(store)
    finally:
        store.close()
    model = _configure(install, {"enabled": True})
    page = json.dumps(_page(model), ensure_ascii=False)
    detail = json.dumps(model.request(model.snapshot(), contract.request_id_for("process", process)),
                        ensure_ascii=False)
    for text in (page, detail):
        assert SECRET_COMMAND not in text and SECRET_PROMPT not in text and "<workspace>" not in text


@pytest.mark.parametrize(("backend", "exit_code", "expected"), [
    ("starting", None, ("accepted", None)), ("running", None, ("running", None)),
    ("exited", 0, ("completed", None)), ("exited", 3, ("failed", "exit_code_nonzero")),
    ("exited", None, ("outcome_unknown", "outcome_not_recorded")), ("exited", True, ("outcome_unknown", "outcome_not_recorded")),
    ("timed_out", None, ("timeout", None)), ("stopped", None, ("cancelled", None)),
    ("interrupted", None, ("interrupted", None)), ("expired", None, ("expired", None)),
    ("zombie", None, ("outcome_unknown", "unrecognized_backend_state")),
])
def test_process_states_are_registered(backend, exit_code, expected) -> None:
    assert contract.map_request_state("process", backend, exit_code=exit_code) == expected


def test_restart_recovery_keeps_its_reason(install) -> None:
    store = _owner(install)
    try:
        store.reserve_job(f"job_{_hex()}", {"operation": "image_read", "state": "queued",
                                            "status": {"created_at": datetime.now(timezone.utc).timestamp()}})
        _session, run = _run(store, state="running")
    finally:
        store.close()
    _owner(install).close()  # a restarted service recovers what was in flight
    items = {item["kind"]: item for item in _page(_configure(install, {"enabled": True}))["items"]}
    assert (items["job"]["state"], items["job"]["state_reason"]) == ("interrupted", "server_restart")
    assert items["job"]["finished_at"] is not None
    assert (items["agent_run"]["state"], items["agent_run"]["state_reason"]) == ("outcome_unknown", "server_restart")
    assert items["agent_run"]["result_availability"] == "unavailable"


def test_expired_rows_are_expired_not_missing(install, monkeypatch) -> None:
    store = _owner(install)
    try:
        job = _job(store)
    finally:
        store.close()
    model = _configure(install, {"enabled": True})
    later = datetime.now(timezone.utc).timestamp() + 8 * 86400
    monkeypatch.setattr(runtime_state, "time", SimpleNamespace(time=lambda: later, monotonic=lambda: 0.0))
    item = _page(model)["items"][0]
    assert (item["job_id"], item["state"], item["result_availability"]) == (job, "expired", "expired")


# ---------------------------------------------------------------- paging

def test_keyset_pages_neither_skip_nor_repeat_under_new_writes(install) -> None:
    store = _owner(install)
    try:
        written = [_job(store) for _ in range(5)]
        model = _configure(install, {"enabled": True})
        first = _page(model, limit=2)
        assert first["total_estimate"] == 5 and first["next_cursor"]
        newer = _job(store)  # written after the first page was served
        seen = list(first["items"])
        cursor = first["next_cursor"]
        for _ in range(5):  # three pages are enough; a cursor that never advances fails here
            if not cursor:
                break
            page = _page(model, cursor=cursor, limit=2)
            assert page["snapshot_time"] == first["snapshot_time"]
            assert page["total_estimate"] == first["total_estimate"]
            seen += page["items"]
            cursor = page["next_cursor"]
        assert cursor is None
    finally:
        store.close()
    ids = [i["job_id"] for i in seen]
    assert sorted(ids) == sorted(written) and newer not in ids
    assert [i["updated_at"] for i in seen] == sorted((i["updated_at"] for i in seen), reverse=True)


@pytest.mark.parametrize("cursor", [
    "pc_", "pc_" + "A" * 10, "job_x",
    request_merge.encode_cursor(KEY_V3)[:-2],                                 # truncated
    request_merge.encode_cursor((1.0, "session", *KEY_V3[2:])),             # not a request kind
    request_merge.encode_cursor((float("nan"), *KEY_V3[1:])),
    request_history.encode_cursor((1.0, "job", "job_x", 10, "a" * 64, 1761438511.0, 4)),  # version 2
])
def test_foreign_cursors_are_rejected(install, cursor) -> None:
    store = _owner(install)
    store.close()
    model = _configure(install, {"enabled": True})
    with pytest.raises(HistoryUnavailable) as raised:
        model.requests(model.snapshot(), cursor=cursor)
    assert raised.value.code == "INVALID_CURSOR"


def test_cursor_round_trip() -> None:
    key = KEY_V3
    assert request_merge.decode_cursor(request_merge.encode_cursor(key)) == key
    assert contract.ID_PATTERNS["page_cursor"].fullmatch(request_merge.encode_cursor(key))


def test_equal_update_times_page_by_store_kind_then_id(install) -> None:
    store = _owner(install)
    try:
        for _ in range(3):
            _job(store)
        _run(store)
        _process(store)
        with store._db:
            store._db.execute("UPDATE objects SET updated=? WHERE kind IN ('job','run','process')",
                              (datetime.now(timezone.utc).timestamp(),))
    finally:
        store.close()
    model, items, cursor = _configure(install, {"enabled": True}), [], None
    for _ in range(6):
        page = _page(model, cursor=cursor, limit=1)
        items.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert cursor is None and len(items) == 5
    keys = [(request_history.STORE_KINDS[item["kind"]],
             item[contract.REQUEST_ID_RELATIONS[item["kind"]]["primary"]]) for item in items]
    assert keys == sorted(set(keys))


@pytest.mark.parametrize("exit_code", [False, 0.0, "0"])
def test_non_integer_exit_codes_never_prove_success(exit_code) -> None:
    assert contract.map_request_state("process", "exited", exit_code=exit_code) == (
        "outcome_unknown", "outcome_not_recorded")


@pytest.mark.parametrize("kind", [[], {}, None])
def test_cursor_kind_must_be_text(kind) -> None:
    payload = [3, 1.0, "job", "job_x", True, 10, "a" * 64, None, 0, "b" * 64, 1761438511.0, 4]
    payload[2] = kind
    cursor = "pc_" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    with pytest.raises(ValueError):
        request_merge.decode_cursor(cursor)


@pytest.mark.parametrize("change", ["update", "delete"])
def test_changed_rows_in_a_page_range_require_a_restart(install, change) -> None:
    store = _owner(install)
    try:
        written = [_job(store) for _ in range(4)]
        model = _configure(install, {"enabled": True})
        first = _page(model, limit=2)
        returned = {item["job_id"] for item in first["items"]}
        unread = next(item for item in written if item not in returned)
        if change == "update":
            saved = store.get("job", unread, body=False)
            store.put("job", unread, saved["metadata"], state=saved["state"])
        else:
            with store._db:
                store._db.execute("DELETE FROM objects WHERE kind='job' AND id=?", (unread,))
        with pytest.raises(HistoryUnavailable) as raised:
            model.requests(model.snapshot(), cursor=first["next_cursor"], limit=2)
        assert (raised.value.code, raised.value.reason) == ("INVALID_CURSOR", "request_history_changed")
    finally:
        store.close()


def test_writes_to_returned_active_rows_do_not_break_paging(install) -> None:
    store = _owner(install)
    try:
        written = [_job(store) for _ in range(5)]
        session_id, run_id = _run(store, "running")
        agent_process = _hex()
        process_metadata = {"owner": "agent", "status": {"state": "running", "running": True}, "authority": {}}
        store.put("process", agent_process, process_metadata, state="running")
        model = _configure(install, {"enabled": True})
        first = _page(model, limit=2)
        assert run_id in {item["run_id"] for item in first["items"]}
        seen, cursor = list(first["items"]), first["next_cursor"]
        for _ in range(5):
            if not cursor:
                break
            # An active run records each event and its process streams output: both
            # rows were already returned and keep moving to the top between pages.
            saved = store.get("run", run_id, body=False)
            store.put("run", run_id, saved["metadata"], parent=session_id, state="running")
            store.put("process", agent_process, process_metadata, state="running")
            page = _page(model, cursor=cursor, limit=2)
            assert page["total_estimate"] == first["total_estimate"]
            seen += page["items"]
            cursor = page["next_cursor"]
        assert cursor is None
    finally:
        store.close()
    ids = [item["job_id"] or item["run_id"] for item in seen]
    assert sorted(ids) == sorted([*written, run_id])


def test_agent_owned_processes_take_no_page_slot_count_or_digest(install) -> None:
    # Review P2-2: they are left out before the page is planned, not after.
    store = _owner(install)
    try:
        metadata = {"owner": "agent", "status": {"state": "running", "running": True}, "authority": {}}
        older = _job(store)
        inside = _hex()
        store.put("process", inside, metadata, state="running")
        newer = _job(store)
        store.put("process", _hex(), metadata, state="running")
        model = _configure(install, {"enabled": True})
        first = _page(model, limit=1)
        assert [item["job_id"] for item in first["items"]] == [newer] and first["total_estimate"] == 2
        store.put("process", inside, metadata, state="running")
        second = _page(model, cursor=first["next_cursor"], limit=1)
        assert [item["job_id"] for item in second["items"]] == [older] and second["next_cursor"] is None
    finally:
        store.close()


@pytest.mark.parametrize(("field", "value"), [
    (0, True), (0, 2), (1, True), (1, 10**1000), (2, []), (2, {}), (2, "session"), (3, {}), (3, ""),
    (4, 1), (4, None), (5, True), (5, 2**63), (6, []), (6, "a" * 63), (7, 1), (7, "C" * 32),
    (8, -1), (9, None), (10, 10**1000), (10, float("nan")), (10, 0), (11, True), (11, -1),
])
def test_cursor_fields_have_strict_types_and_bounds(field, value) -> None:
    payload = [3, 1.0, "job", "job_x", True, 10, "a" * 64, None, 0, "b" * 64, 1761438511.0, 4]
    request_merge.decode_cursor("pc_" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("="))
    payload[field] = value
    cursor = "pc_" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    with pytest.raises(ValueError):
        request_merge.decode_cursor(cursor)


def test_deeply_nested_cursor_json_is_an_input_error() -> None:
    raw = ("[" * 1200 + "0" + "]" * 1200).encode()
    cursor = "pc_" + base64.urlsafe_b64encode(raw).decode().rstrip("=")
    assert contract.ID_PATTERNS["page_cursor"].fullmatch(cursor)
    with pytest.raises(ValueError):
        request_merge.decode_cursor(cursor)


@pytest.mark.parametrize(("state", "expected"), [
    ("running", "cancel_requested"), ("cancelled", "cancelled"), ("outcome_unknown", "outcome_unknown"),
])
def test_run_cancellation_intent_does_not_invent_a_terminal_outcome(install, state, expected) -> None:
    store = _owner(install)
    try:
        session, run = _run(store, state=state)
        saved = store.get("run", run, body=False)
        saved["metadata"]["cancelled"] = True
        store.put("run", run, saved["metadata"], parent=session, state=state)
    finally:
        store.close()
    item = _page(_configure(install, {"enabled": True}))["items"][0]
    assert item["state"] == expected


def test_missing_end_time_does_not_invent_an_execution_duration(install) -> None:
    store = _owner(install)
    try:
        _run(store, state="succeeded")
    finally:
        store.close()
    item = _page(_configure(install, {"enabled": True}))["items"][0]
    assert item["finished_at"] == item["updated_at"]
    assert item["duration_ms"] is None


def test_agent_owned_process_is_not_a_second_public_request(install) -> None:
    store = _owner(install)
    try:
        process = _process(store)
        saved = store.get("process", process, body=False)
        saved["metadata"]["owner"] = "agent"
        store.put("process", process, saved["metadata"], state=saved["state"])
    finally:
        store.close()
    model = _configure(install, {"enabled": True})
    assert _page(model)["items"] == []
    with pytest.raises(HistoryUnavailable) as raised:
        model.request(model.snapshot(), contract.request_id_for("process", process))
    assert raised.value.code == "REQUEST_NOT_FOUND"


def test_never_started_job_does_not_report_queue_time_as_execution(install) -> None:
    store = _owner(install)
    try:
        _job(store, state="cancelled", started_at=None, duration_ms=120000)
    finally:
        store.close()
    item = _page(_configure(install, {"enabled": True}))["items"][0]
    assert item["state"] == "cancelled" and item["duration_ms"] is None


def test_expired_running_job_uses_expiry_time_without_a_final_duration(install, monkeypatch) -> None:
    store = _owner(install)
    try:
        job = _job(store, state="running", finished_at=None)
        expires = store.get("job", job, body=False)["expires"]
    finally:
        store.close()
    model = _configure(install, {"enabled": True})
    model.clock = lambda: expires + 1
    monkeypatch.setattr(runtime_state, "time", SimpleNamespace(time=lambda: expires + 1, monotonic=lambda: 0))
    item = _page(model)["items"][0]
    assert item["state"] == "expired" and item["finished_at"] == contract.utc_timestamp(expires)
    assert item["duration_ms"] is None


@pytest.mark.parametrize("field", [0, 1, 2])
def test_malformed_cursor_json_is_an_http_input_error(plane, field) -> None:
    values = [[], 10**1000, {}]
    payload = [3, 1.0, "job", "job_x", True, 10, "a" * 64, None, 0, "b" * 64, 1761438511.0, 4]
    encode = lambda value: "pc_" + base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    request_merge.decode_cursor(encode(payload))  # only the field under test is wrong
    payload[field] = values[field]
    status, doc = _call(plane, f"/api/v1/requests?cursor={encode(payload)}", _session(plane))
    assert status == 400 and doc["errors"][0]["code"] == "INVALID_CURSOR"


# -------------------------------------------------------------- dashboard

def test_dashboard_counts_today_from_the_same_snapshot_as_its_recent_requests(install) -> None:
    store = _owner(install)
    try:
        for _ in range(7):
            _job(store)
    finally:
        store.close()
    model = _configure(install, {"enabled": True})
    data = model.dashboard(model.snapshot())
    assert schemas.validate("Dashboard", data) == []
    assert len(data["recent_requests"]) == 5 and data["recent_requests_reason"] is None
    unstamped = lambda items: [{**i, "observed_at": None} for i in items]
    assert unstamped(data["recent_requests"]) == unstamped(_page(model, limit=5)["items"])
    stats = data["stats"]
    assert (stats["requests"], stats["requests_reason"], stats["failed"], stats["failed_reason"]) == (7, None, 0, None)


@pytest.mark.parametrize(("persistence", "prepare", "code", "reason"), [
    (None, None, "STATE_DISABLED", "persistence_disabled"),
    ({"enabled": True}, None, "STATE_NOT_READY", "storage_not_initialized"),
    ({"enabled": True}, "corrupt", "STATE_NOT_READY", "storage_unreadable"),
])
def test_an_unread_store_lists_nothing(install, persistence, prepare, code, reason) -> None:
    if prepare:
        _owner(install).close()
        (install["history"] / "runtime.sqlite3").write_bytes(b"not a database".ljust(4096, b"\0"))
    model = _configure(install, persistence, records_off=True)  # neither source can be listed
    with pytest.raises(HistoryUnavailable) as raised:
        model.requests(model.snapshot())
    assert (raised.value.code, raised.value.reason) == (code, reason)
    data = model.dashboard(model.snapshot())
    assert (data["recent_requests"], data["recent_requests_reason"]) == (None, reason)
    assert data["stats"]["requests_reason"] == reason


# -------------------------------------------------------------- detail

def test_detail_is_honest_about_what_it_does_not_read(install) -> None:
    store = _owner(install)
    try:
        session, run = _run(store, state="running")
    finally:
        store.close()
    _owner(install).close()
    model = _configure(install, {"enabled": True})
    data = model.request(model.snapshot(), contract.request_id_for("agent_run", run))
    assert schemas.validate("RequestDetail", data) == []
    assert data["summary"]["state"] == "outcome_unknown"
    assert (data["parameters"], data["approvals"]) == ([], [])
    assert data["events"] == {"available_from_seq": 0, "next_seq": 0, "has_more": False}
    assert data["redaction"] == "full" and data["actions"] == ["inspect", "start_new_request"]
    assert data["result"]["reason_code"] == "server_restart"
    # The store keeps no separate start time for a run.
    assert [(s["phase"], s["state"], s["at"] is not None, s["note"]) for s in data["timeline"]] == [
        ("received", "done", True, None), ("running", "failed", False, "服务在运行中重启，结果未知"),
        ("result", "skipped", False, None)]


def _timeline(install, request_id: str) -> list[tuple]:
    model = _configure(install, {"enabled": True})
    data = model.request(model.snapshot(), request_id)
    assert schemas.validate("RequestDetail", data) == []
    return [(s["phase"], s["state"], s["at"], s["note"]) for s in data["timeline"]]


def test_a_job_timeline_uses_the_times_its_status_records(install) -> None:
    store = _owner(install)
    try:
        job = _job(store)
        status = store.get("job", job, body=False)["metadata"]["status"]
    finally:
        store.close()
    at = [contract.utc_timestamp(status[key]) for key in ("created_at", "started_at", "finished_at")]
    assert _timeline(install, contract.request_id_for("job", job)) == [
        ("received", "done", at[0], None), ("running", "done", at[1], None), ("result", "done", at[2], None)]


def test_a_job_cancelled_before_it_started_skips_running(install) -> None:
    store = _owner(install)
    try:
        job = _job(store, state="cancelled", started_at=None)
    finally:
        store.close()
    steps = _timeline(install, contract.request_id_for("job", job))
    assert steps[1:] == [("running", "skipped", None, None), ("result", "failed", steps[2][2], "已取消")]


def test_a_process_timeline_starts_when_it_started_and_names_a_nonzero_exit(install) -> None:
    store = _owner(install)
    try:
        process = _process(store, exit_code=1)
    finally:
        store.close()
    steps = _timeline(install, contract.request_id_for("process", process))
    assert [step[:2] for step in steps] == [("received", "done"), ("running", "done"), ("result", "failed")]
    assert steps[0][2] == steps[1][2] is not None and steps[2][3] == "退出码非零"


def test_a_reserved_start_without_launch_evidence_claims_no_execution_step(install) -> None:
    # The intent row has started_at but no pid; a run row has only created_epoch.
    store = _owner(install)
    try:
        process = _process(store, state="stopped", exit_code=None, pid=None)
        _, run = _run(store, state="expired")
    finally:
        store.close()
    for request_id in (contract.request_id_for("process", process), contract.request_id_for("agent_run", run)):
        steps = _timeline(install, request_id)
        assert [step[:2] for step in steps] == [("received", "done"), ("result", "failed")]


@pytest.mark.parametrize(("request_id", "code"), [
    ("req_job_" + "0" * 32, "REQUEST_NOT_FOUND"), ("req_call_" + "0" * 32, "REQUEST_NOT_FOUND"),
    ("req_grant_" + "0" * 32, "REQUEST_NOT_FOUND"), ("job_" + "0" * 32, "INVALID_REQUEST"),
])
def test_unknown_requests_are_not_found(install, request_id, code) -> None:
    _owner(install).close()
    model = _configure(install, {"enabled": True})
    with pytest.raises(HistoryUnavailable) as raised:
        model.request(model.snapshot(), request_id)
    assert raised.value.code == code


# ------------------------------------------------------------ boundary

def test_request_reads_never_take_the_owner_path(install, monkeypatch) -> None:
    store = _owner(install)
    try:
        job = _job(store)
        _run(store)
        _process(store)
    finally:
        store.close()
    model = _configure(install, {"enabled": True})
    calls: list[str] = []

    def forbid(name: str):
        def refuse(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} called by a request read")
        return refuse

    for owner, name in [(RuntimeStore, "__init__"), (RuntimeStore, "_recover"), (RuntimeStore, "cleanup"),
                        (RuntimeStore, "put"), (RuntimeStore, "reserve_task"), (RuntimeStore, "_clock"),
                        (RuntimeQuery, "backup"), (execution_paths.FileLock, "acquire")]:
        monkeypatch.setattr(owner, name, forbid(f"{owner.__name__}.{name}"))
    for module in (execution_paths, runtime_state):
        monkeypatch.setattr(module, "private_directory", forbid("private_directory"))
    for module in (environment_admin, runtime_admin):
        monkeypatch.setattr(module, "update_local_transaction", forbid("update_local_transaction"))
    bodies: list[bool] = []
    get = RuntimeStore.get
    monkeypatch.setattr(RuntimeStore, "get", lambda self, *a, body=True: bodies.append(body) or get(self, *a, body=body))
    tree = {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in install["history"].iterdir()}
    config = install["local"].read_bytes()
    snapshot = model.snapshot()
    model.requests(snapshot)
    model.request(snapshot, contract.request_id_for("job", job))
    model.dashboard(snapshot)
    assert calls == [] and bodies and not any(bodies)  # metadata only, never a result body
    assert {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in install["history"].iterdir()} == tree
    assert install["local"].read_bytes() == config


# ---------------------------------------------------------------- HTTP

@pytest.fixture
def plane(install):
    store = _owner(install)
    try:
        install["job"] = _job(store)
    finally:
        store.close()
    server = ControlPlane(_configure(install, {"enabled": True}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.close()
    thread.join(5)


def _call(plane: ControlPlane, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", plane.port, timeout=10)
    try:
        connection.request("GET" if path != "session" else "POST", path if path != "session" else contract.SESSION_ROUTE,
                           headers={"Host": f"127.0.0.1:{plane.port}", **(headers or {})})
        response = connection.getresponse()
        raw = response.read()
        cookie = response.getheader("Set-Cookie")
    finally:
        connection.close()
    doc = json.loads(raw) if raw.startswith(b"{") else {"page": raw.decode(), "cookie": cookie}
    if raw.startswith(b"{"):
        assert schemas.validate("Envelope", doc) == []
        doc["cookie"] = cookie
    return response.status, doc


def _session(plane: ControlPlane) -> dict[str, str]:
    nonce = re.search(rf'<meta name="{contract.NONCE_META_NAME}" content="([^"]+)">', _call(plane, "/")[1]["page"])
    status, doc = _call(plane, "session", {"Origin": f"http://127.0.0.1:{plane.port}",
                                           "X-TianCheng-UI-Nonce": nonce.group(1)})
    assert status == 200
    return {"Cookie": doc["cookie"].split(";", 1)[0]}


def test_requests_routes_are_live_contract_responses(plane: ControlPlane, install) -> None:
    assert _call(plane, "/api/v1/requests")[0] == 401
    cookie = _session(plane)
    status, doc = _call(plane, "/api/v1/requests?limit=10", cookie)
    assert status == 200 and schemas.validate("RequestPage", doc["data"]) == []
    assert "REQUEST_HISTORY_PARTIAL" in {w["code"] for w in doc["warnings"]}
    request_id = doc["data"]["items"][0]["request_id"]
    assert request_id == contract.request_id_for("job", install["job"])
    status, detail = _call(plane, f"/api/v1/requests/{request_id}", cookie)
    assert status == 200 and schemas.validate("RequestDetail", detail["data"]) == []
    status, dashboard = _call(plane, "/api/v1/dashboard", cookie)
    assert dashboard["data"]["recent_requests"][0]["request_id"] == request_id
    assert "REQUEST_HISTORY_PARTIAL" in {w["code"] for w in dashboard["warnings"]}
    status, boot = _call(plane, "/api/v1/bootstrap", cookie)
    assert boot["data"]["capabilities"]["requests"] == {"read": True, "actions": {"cancel": False},
                                                         "reason": "read_only_phase"}
    assert str(install["history"]) not in json.dumps(doc, ensure_ascii=False)


@pytest.mark.parametrize(("path", "status", "code"), [
    ("/api/v1/requests?limit=0", 400, "INVALID_REQUEST"), ("/api/v1/requests?limit=201", 400, "INVALID_REQUEST"),
    ("/api/v1/requests?limit=%EF%BC%95", 400, "INVALID_REQUEST"), ("/api/v1/requests?state=failed", 400, "INVALID_REQUEST"),
    ("/api/v1/requests?limit=1&limit=2", 400, "INVALID_REQUEST"), ("/api/v1/requests?cursor=pc_x", 400, "INVALID_CURSOR"),
    ("/api/v1/requests/nope", 400, "INVALID_REQUEST"), ("/api/v1/requests/req_call_" + "0" * 32, 404, "REQUEST_NOT_FOUND"),
    ("/api/v1/requests/req_job_" + "0" * 32 + "/events", 404, "UNKNOWN_ROUTE"),
])
def test_bad_request_reads_are_rejected(plane: ControlPlane, path, status, code) -> None:
    got, doc = _call(plane, path, _session(plane))
    assert (got, doc["errors"][0]["code"]) == (status, code)
