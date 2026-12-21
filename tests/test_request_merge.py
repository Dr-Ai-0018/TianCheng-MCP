"""Merged /requests pages: visibility, visible-row digests, cursor v3, gate, warnings and tool-call DTOs (C2-4b §3.5, §4–5)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
import uuid

import pytest

from tiancheng_mcp.control_api import contract, request_merge, schemas
from tiancheng_mcp.control_api.environment_probe import EnvironmentProbe
from tiancheng_mcp.control_api.read_model import HistoryUnavailable, ReadModel
from tiancheng_mcp.control_api.request_merge import PageChanged, plan
from tiancheng_mcp.execution_config import CaptureSettings
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_store import ExecutionStore
from tiancheng_mcp.runtime_state import PersistenceSettings, RuntimeStore

REPO = Path(__file__).resolve().parents[1]
NOW = 1761438600.0


def page(history, calls, links=None, before=None, limit=10, build="b" * 32):
    return plan(history, calls, links or {}, build, before, limit, NOW)


def ids(result):
    return [row[2] for row in result["page"]]


# ------------------------------------------------------------ plan

def test_a_call_is_hidden_by_the_object_it_created_and_the_best_object_wins():
    history = [(1, "job", "J", 50.0), (2, "process", "P", 40.0), (3, "job", "K", 30.0)]
    calls = [(1, "call", "x", 60.0), (2, "call", "y", 20.0), (3, "call", "z", 10.0)]
    links = {("job", "J"): "x", ("process", "P"): "x", ("job", "K"): "y", ("job", "gone"): "z"}
    result = page(history, calls, links)
    # x is represented by P (process > job hides J); y by K; z's job is not in the store.
    assert ids(result) == ["P", "K", "z"] and result["total"] == 3 and result["next"] is None


def test_without_history_every_call_is_listed_and_without_an_index_every_object():
    links = {("job", "J"): "x"}
    assert ids(page(None, [(1, "call", "x", 1.0)], links)) == ["x"]
    assert ids(page([(1, "job", "J", 1.0), (2, "process", "P", 2.0)], None)) == ["P", "J"]


def test_equal_times_order_by_kind_then_id_across_sides():
    history = [(1, "job", "b", 5.0), (2, "job", "a", 5.0), (3, "run", "a", 5.0)]
    calls = [(1, "call", "z", 5.0)]
    assert ids(page(history, calls)) == ["z", "a", "b", "a"]


def walk(history_at, calls_at, links_at, limit):
    """Page through, letting the sources change between pages; returns ids or the error."""
    seen, before, step = [], None, 0
    while True:
        result = page(history_at(step), calls_at(step), links_at(step), before, limit)
        seen += ids(result)
        before, step = result["next"], step + 1
        if before is None:
            return seen


def test_review_counterexample_hidden_rows_change_freely():
    # limit=1: R (100) returned, C (90) hidden by R, D (80) pending; then R→111 and C→110 (row 1).
    def calls(step):
        return [(1, "call", "C", 90.0), (2, "call", "D", 80.0)] if step == 0 else \
            [(3, "call", "C", 110.0), (2, "call", "D", 80.0)]

    def history(step):
        return [(1, "run", "R", 100.0)] if step == 0 else [(2, "run", "R", 111.0)]

    assert walk(history, calls, lambda step: {("run", "R"): "C"}, 1) == ["R", "D"]


def test_a_pending_visible_row_turning_hidden_invalidates_the_cursor():
    # Row 5: unreturned visible C gains a job J inserted after the round began.
    first = page([], [(1, "call", "A", 9.0), (2, "call", "C", 5.0)], limit=1)
    with pytest.raises(PageChanged):
        page([(1, "job", "J", 1.0)], [(1, "call", "A", 9.0), (2, "call", "C", 5.0)],
             {("job", "J"): "C"}, first["next"], 1)


def test_a_deleted_representative_reveals_a_row_ahead_but_not_behind():
    history = [(1, "run", "R", 100.0), (2, "job", "Y", 80.0), (3, "job", "Z", 50.0)]
    calls = [(1, "call", "C", 90.0), (2, "call", "B", 120.0)]
    links = {("run", "R"): "C"}
    without_r = history[1:]
    first = page(history, calls, links, limit=1)  # B; C is hidden and still ahead
    assert ids(first) == ["B"]
    with pytest.raises(PageChanged):  # row 7: R deleted while C is ahead of the cursor
        page(without_r, calls, links, first["next"], 1)
    second = page(history, calls, links, first["next"], 1)
    third = page(history, calls, links, second["next"], 1)  # the cursor passes C (90) at Y (80)
    fourth = page(without_r, calls, links, third["next"], 1)  # row 7′: C was represented by the shown R
    assert [ids(second), ids(third), ids(fourth)] == [["R"], ["Y"], ["Z"]] and fourth["next"] is None


def test_hidden_prefix_is_skipped_and_an_exhausted_range_ends_the_round():
    history = [(n, "job", f"J{n:03}", 1000.0 - n) for n in range(1, 601)] + [(601, "process", "P", 1.0)]
    links = {("job", f"J{n:03}"): "x" for n in range(1, 601)} | {("process", "P"): "x"}
    result = page(history, [], links, limit=5)
    assert ids(result) == ["P"] and result["next"] is None and result["total"] == 1
    assert page([], [], limit=5) == {"page": [], "next": None, "snapshot_time": NOW, "total": 0}


def test_new_rows_stay_out_of_the_round_and_a_side_change_invalidates_it():
    calls = [(1, "call", "a", 3.0), (2, "call", "b", 2.0)]
    first = page([], calls, limit=1)
    later = page([], calls + [(3, "call", "new", 9.0)], before=first["next"], limit=1)
    assert ids(later) == ["b"] and later["total"] == 2 and later["snapshot_time"] == NOW
    with pytest.raises(PageChanged):
        page([], calls, before=first["next"], limit=1, build="c" * 32)  # index rebuilt
    with pytest.raises(PageChanged):
        page(None, calls, before=first["next"], limit=1)  # history became unreadable


def test_call_content_in_the_digest_catches_changes_in_place_but_not_a_round_trip():
    # Review P2-1: a recomputed call keeps its row number, so its content is compared.
    running = [(1, "call", "old", 1.0, "running"), (2, "call", "new", 2.0, "completed")]
    first = page([], running, limit=1)
    assert ids(page([], running, before=first["next"], limit=1)) == ["old"]
    with pytest.raises(PageChanged):
        page([], [(1, "call", "old", 1.0, "outcome_unknown"), running[1]], before=first["next"], limit=1)


def test_cursor_v3_round_trip_and_strictness():
    key = (5.0, "call", "a" * 32, False, 0, "a" * 64, None, 7, "b" * 64, NOW, 3)
    cursor = request_merge.encode_cursor(key)
    assert request_merge.decode_cursor(cursor) == key and contract.ID_PATTERNS["page_cursor"].fullmatch(cursor)
    with pytest.raises(ValueError):
        request_merge.decode_cursor(request_merge.encode_cursor((5.0, "session", *key[2:])))


# ------------------------------------------------------------ read model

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
            "client": client, "history": tmp_path / "history", "records": CaptureSettings.parse({}).root(root)}  # the default the read side uses on this platform


def configure(install, *, persistence=False, records="summary") -> ReadModel:
    document = {"workspace": str(install["workspace"]), "tunnelClient": str(install["client"]),
                "runtimeStateDirectory": str(install["history"]), "observability": {"mode": records},
                "persistence": {"enabled": persistence}}
    install["local"].write_text(json.dumps(document), encoding="utf-8")
    return ReadModel(install["root"], install["local"], platform="windows", state_dir=install["root"] / "state",
                     environ={}, clock=lambda: datetime.now(timezone.utc).timestamp(),
                     environment=EnvironmentProbe("windows", which=lambda name: None))


def record_calls(install, count=2, *, job=None):
    """Real execution records under the default root; returns the invocation ids."""
    store = ExecutionStore(install["records"])
    sink = EventSink(store)
    invocations = []
    for i in range(count):
        context = sink.begin_invocation("run_command")
        invocations.append(context.invocation_id)
        sink.emit(context, "tool", "started")
        if job and i == 0:
            from dataclasses import replace
            sink.emit(replace(context, resources={**context.resources, "job_id": job}), "job", "queued")
            sink.emit(context, "tool", "handoff")
        else:
            sink.emit(context, "tool", "completed", operation_outcome="succeeded")
            sink.emit(context, "tool", "response_delivered", operation_outcome="succeeded")
    deadline = time.monotonic() + 30
    while store.health()["synced_seq"] < store.health()["observed_seq"] and time.monotonic() < deadline:
        time.sleep(0.01)
    store.close()
    return invocations


def requests(model, warnings=None, **query):
    data = model.requests(model.snapshot(), warnings=warnings, **query)
    assert schemas.validate("RequestPage", data) == []
    return data


def settled(model):
    """Catch up until the index reports no lag (a fresh index needs a few rounds)."""
    for _ in range(40):
        notes = []
        data = requests(model, notes)
        if "REQUEST_INDEX_BEHIND" not in {w["code"] for w in notes}:
            return data, notes
    pytest.fail("index never caught up")


def test_tool_calls_are_listed_when_only_execution_records_exist(install):
    invocations = record_calls(install)
    model = configure(install)
    data, notes = settled(model)
    assert {item["invocation_id"] for item in data["items"]} == set(invocations)
    item = data["items"][0]
    assert (item["kind"], item["state"], item["title"], item["result_availability"]) == (
        "tool_call", "completed", "工具调用：run_command", "unavailable")
    assert {w["code"] for w in notes} == {"PERSISTENCE_DISABLED"}
    detail = model.request(model.snapshot(), item["request_id"])
    assert schemas.validate("RequestDetail", detail) == [] and detail["actions"] == ["inspect"]
    assert [(step["phase"], step["state"]) for step in detail["timeline"]] == [
        ("received", "done"), ("running", "done"), ("result", "done")]
    assert detail["timeline"][-1]["at"] == detail["summary"]["finished_at"] is not None
    with pytest.raises(HistoryUnavailable) as raised:
        model.request(model.snapshot(), contract.request_id_for("tool_call", uuid.uuid4().hex))
    assert raised.value.code == "REQUEST_NOT_FOUND"


def test_a_job_in_history_represents_its_call_and_takes_the_handoff_title(install):
    job = f"job_{uuid.uuid4().hex}"
    creator, plain = record_calls(install, job=job)
    store = RuntimeStore(install["history"], install["workspace"], PersistenceSettings(enabled=True))
    try:
        store.put("job", job, {"operation": "run_command", "state": "running",
                               "status": {"job_id": job, "state": "running"}, "authority": {}}, state="running")
    finally:
        store.close()
    model = configure(install, persistence=True)
    data, _ = settled(model)
    kinds = {item["kind"]: item for item in data["items"]}
    assert set(kinds) == {"job", "tool_call"} and data["total_estimate"] == 2
    assert kinds["tool_call"]["invocation_id"] == plain
    assert (kinds["job"]["invocation_id"], kinds["job"]["title"]) == (creator, "后台任务：run_command")
    # Q15: the represented call stays readable by its id.
    hidden = model.request(model.snapshot(), contract.request_id_for("tool_call", creator))
    # Its writer has closed without a recorded end: unknown, never left running.
    assert (hidden["summary"]["state"], hidden["summary"]["state_reason"]) == ("outcome_unknown", "server_restart")


def test_paging_merges_both_sides_without_gaps_or_repeats(install):
    invocations = record_calls(install, count=5)
    store = RuntimeStore(install["history"], install["workspace"], PersistenceSettings(enabled=True))
    jobs = [f"job_{uuid.uuid4().hex}" for _ in range(4)]
    try:
        for job in jobs:
            store.put("job", job, {"operation": "image_read", "state": "succeeded",
                                   "status": {"job_id": job, "state": "succeeded"}, "authority": {}},
                      state="succeeded")
    finally:
        store.close()
    model = configure(install, persistence=True)
    settled(model)
    seen, cursor = [], None
    while True:
        data = requests(model, cursor=cursor, limit=2)
        seen += [item["job_id"] or item["invocation_id"] for item in data["items"]]
        cursor = data["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(invocations + jobs) and len(seen) == len(set(seen)) == 9


def test_records_off_with_history_off_is_disabled_and_index_failure_is_a_warning(install, monkeypatch):
    model = configure(install, records="off")
    with pytest.raises(HistoryUnavailable) as raised:
        requests(model)
    assert (raised.value.code, raised.value.reason) == ("STATE_DISABLED", "persistence_disabled")
    RuntimeStore(install["history"], install["workspace"], PersistenceSettings(enabled=True)).close()
    record_calls(install, count=1)
    model = configure(install, persistence=True)

    def broken(*args, **kwargs):
        raise PermissionError("index directory refused")

    monkeypatch.setattr(model, "_request_index", broken)
    notes = []
    data = requests(model, notes)
    assert data["items"] == [] and {w["code"] for w in notes} == {"REQUEST_RECORDS_UNREADABLE"}
    assert "request_index_unreadable" in notes[0]["message"]
    off = []
    requests(configure(install, persistence=True, records="off"), off)
    assert {w["code"] for w in off} == {"REQUEST_RECORDS_OFF"}


def test_capabilities_read_requests_from_either_source():
    read = lambda config: ReadModel.capabilities(config)["requests"]["read"]  # noqa: E731
    assert read({"observability": {"mode": "summary"}}) and read({"persistence": {"enabled": True},
                                                                   "observability": {"mode": "off"}})
    assert not read({"observability": {"mode": "off"}})
