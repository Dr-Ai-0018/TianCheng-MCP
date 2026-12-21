"""C2-8b: request hints from the recent requests window."""
from __future__ import annotations

from datetime import datetime, timezone
import threading
import time

from tiancheng_mcp.control_api import contract, schemas
from tiancheng_mcp.control_api.events import EventHub
from tiancheng_mcp.control_api.read_model import HistoryUnavailable

from test_control_requests import _configure, _hex, _owner, _process, install  # noqa: F401


def _put_job(store, job_id: str, state: str) -> None:
    now = datetime.now(timezone.utc).timestamp()
    status = {"job_id": job_id, "operation": "image_read", "state": state, "cancel_requested": False,
              "created_at": now - 3, "started_at": now - 2, "finished_at": None, "duration_ms": None,
              "result_available": False, "error": None}
    store.put("job", job_id, {"operation": "image_read", "state": state, "status": status, "authority": {}},
              None, state=state)


def _round(hub: EventHub) -> list[dict]:
    """One read of the request window."""

    return hub.observe_requests()


def _gaps(hub: EventHub) -> list[dict]:
    return [event for _, event in hub._buffer if event["type"] == "event_gap"]


def test_new_requests_and_state_changes_publish_after_the_baseline(install) -> None:
    store = _owner(install)
    try:
        hub = EventHub(_configure(install, {"enabled": True}), epoch="0a0b0c0d")
        old = f"job_{_hex()}"
        _put_job(store, old, "running")
        assert _round(hub) == []  # the baseline
        assert _round(hub) == []

        new = f"job_{_hex()}"
        _put_job(store, new, "queued")
        received = _round(hub)
        assert [(e["type"], e["request_id"]) for e in received] == [
            ("request.received", contract.request_id_for("job", new))]
        assert received[0]["data"] == {"tool": "image_read", "state": "accepted"}

        _put_job(store, new, "running")
        _put_job(store, old, "succeeded")
        changed = {e["request_id"]: e for e in _round(hub)}
        assert changed[contract.request_id_for("job", new)]["type"] == "request.running"
        done = changed[contract.request_id_for("job", old)]
        assert (done["type"], done["data"]) == ("request.result_available", {"state": "completed"})

        _process(store, exit_code=2)  # a process is a request too
        assert [e["type"] for e in _round(hub)] == ["request.received"]
        for event in received + list(changed.values()):
            assert schemas.validate("ControlEvent", event) == []
            assert event["topic"] == "requests" and event["stream_seq"] is None
            assert set(event["data"]) <= {"tool", "state"}
        assert _round(hub) == []
    finally:
        store.close()


def test_an_unreadable_window_infers_nothing(install, monkeypatch) -> None:
    store = _owner(install)
    try:
        model = _configure(install, {"enabled": True})
        hub = EventHub(model, epoch="0a0b0c0d")
        job = f"job_{_hex()}"
        _put_job(store, job, "running")
        _round(hub)
        real = model.requests

        def broken(*args, **kwargs):
            raise OSError("disk")

        monkeypatch.setattr(model, "requests", broken)
        assert _round(hub) == []  # not "every request vanished"
        _put_job(store, job, "succeeded")
        monkeypatch.setattr(model, "requests", real)
        assert [e["type"] for e in _round(hub)] == ["request.result_available"]
    finally:
        store.close()


def test_without_any_request_source_the_hub_still_watches_the_rest(install) -> None:
    hub = EventHub(_configure(install, records_off=True), epoch="0a0b0c0d")
    assert hub.observe_requests() == [] and hub.observe_requests() == []
    assert hub._requests is None


def test_a_request_baseline_that_lands_late_sends_every_stream_a_gap(install, monkeypatch) -> None:
    store = _owner(install)
    try:
        model = _configure(install, {"enabled": True})
        hub = EventHub(model, epoch="0a0b0c0d")
        real = model.requests

        def unready(*args, **kwargs):
            raise HistoryUnavailable("STATE_NOT_READY", "storage_unreadable")

        monkeypatch.setattr(model, "requests", unready)
        hub.observe()
        assert _round(hub) == [] and hub.ready(0)  # streams go ahead without a request baseline
        assert _gaps(hub) == []
        monkeypatch.setattr(model, "requests", real)
        _put_job(store, f"job_{_hex()}", "running")  # the page may have read before this
        assert _round(hub) == []
        gaps = _gaps(hub)
        assert len(gaps) == 1 and gaps[0]["gap"]["reason"] == "unknown"
        assert schemas.validate("ControlEvent", gaps[0]) == []
        _round(hub)
        assert len(_gaps(hub)) == 1
    finally:
        store.close()


def test_a_stream_released_before_the_baselines_gets_a_gap_once_they_land(install) -> None:
    hub = EventHub(_configure(install, {"enabled": True}), epoch="0a0b0c0d")
    assert not hub.ready(0)
    hub.observe()
    assert _gaps(hub) == []
    _round(hub)
    assert len(_gaps(hub)) == 1
    hub.observe()
    _round(hub)
    assert len(_gaps(hub)) == 1


def test_a_slow_request_window_never_holds_up_runtime_hints(install, monkeypatch) -> None:
    from test_control_api_readonly import _write_state

    model = _configure(install, {"enabled": True})
    hub = EventHub(model, epoch="0a0b0c0d", interval=0.02)
    hub.observe()  # baseline facts
    release = threading.Event()
    real = model.requests

    def slow(*args, **kwargs):
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(model, "requests", slow)
    assert hub.acquire()
    try:
        _write_state({"state": install["root"] / "state"})
        deadline = time.monotonic() + 5
        while not any(e["type"] == "runtime.state_changed" for _, e in hub._buffer) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert any(e["type"] == "runtime.state_changed" for _, e in hub._buffer)
    finally:
        release.set()
        hub.release()
        hub.close()
