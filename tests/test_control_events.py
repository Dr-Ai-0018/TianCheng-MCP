"""C2-8a: live hints derived from the read model, and the SSE route that streams them."""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time

import pytest

from tiancheng_mcp.control_api import contract, schemas, server as server_module
from tiancheng_mcp.control_api.events import EventHub
from tiancheng_mcp.control_api.server import ControlPlane

from test_control_api_readonly import Clock, _call, _model, _session, _write_state, install  # noqa: F401

ALLOWED_DATA = {
    "runtime.state_changed": {"service_state", "reason_code", "generation"},
    "tunnel.state_changed": {"tunnel_state", "reason_code"},
    "runtime.health_changed": {"mcp_roundtrip_state", "active_config_state"},
    "config.revision_changed": {"config_revision"},
    "storage.health_changed": {"storage_state", "reason_code"},
}


def _hub(install, clock=None, **options) -> EventHub:
    return EventHub(_model(install, clock or Clock()), clock=clock or Clock(), epoch="0a0b0c0d", **options)


def _set_local(install, **fields) -> None:
    doc = json.loads(install["local"].read_text(encoding="utf-8"))
    doc.update(fields)
    install["local"].write_text(json.dumps(doc), encoding="utf-8")


def _assert_clean(event: dict) -> None:
    assert schemas.validate("ControlEvent", event) == []
    if event["type"] != "event_gap":
        assert set(event["data"]) <= ALLOWED_DATA[event["type"]]


# ------------------------------------------------------------- the hub

def test_first_reading_is_a_baseline_and_only_state_changes_publish(install) -> None:
    clock = Clock()
    hub = _hub(install, clock)
    assert hub.observe() == []
    clock.now += 60  # time alone is not a change
    assert hub.observe() == []
    _write_state(install)
    published = hub.observe()
    kinds = {e["type"] for e in published}
    assert {"runtime.state_changed", "tunnel.state_changed"} <= kinds
    running = next(e for e in published if e["type"] == "runtime.state_changed")
    assert running["data"]["service_state"] == "running"
    assert running["instance_generation"] == running["data"]["generation"] is not None
    for event in published:
        _assert_clean(event)
    assert hub.observe() == []
    _write_state(install, generation=2)
    restarted = [e for e in hub.observe() if e["type"] == "runtime.state_changed"]
    assert restarted and restarted[0]["data"]["generation"] != running["data"]["generation"]


def test_a_config_source_change_from_any_entry_publishes_its_revision(install) -> None:
    hub = _hub(install)
    hub.observe()
    _set_local(install, defaultAgent="codex")
    published = hub.observe()
    assert [e["type"] for e in published] == ["config.revision_changed"]
    event = published[0]
    _assert_clean(event)
    assert event["topic"] == "config"
    assert event["data"]["config_revision"] == hub.read_model.snapshot().config_revision


def test_an_unreadable_config_is_a_config_change_both_ways(install) -> None:
    hub = _hub(install)
    hub.observe()
    revision = hub.read_model.snapshot().config_revision
    good = install["local"].read_text(encoding="utf-8")
    install["local"].write_text("{", encoding="utf-8")
    broke = hub.observe()
    assert [(e["type"], e["data"]) for e in broke] == [("config.revision_changed", {"config_revision": None})]
    assert hub.observe() == []
    install["local"].write_text(good, encoding="utf-8")
    back = hub.observe()
    assert [(e["type"], e["data"]) for e in back] == [("config.revision_changed", {"config_revision": revision})]


def test_a_change_after_the_stream_is_ready_is_never_the_baseline(install) -> None:
    # The page's catch-up read follows the open stream, so the stream waits for the baseline.
    hub = _hub(install, interval=0.02)
    assert not hub.ready(0)
    assert hub.acquire()
    try:
        assert hub.ready(5)
        _write_state(install)  # after the page's catch-up read
        deadline = time.monotonic() + 5
        while hub.head == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert hub.head > 0
    finally:
        hub.release()


def test_a_restart_gap_survives_the_longest_foreign_id(install) -> None:
    hub = _hub(install)
    _, gap = hub.resume("ev_ffffffff_" + "9" * 19)
    assert gap["gap"] == {"from_event_id": None, "to_event_id": None, "reason": "control_plane_restarted"}


def test_resume_replays_kept_events_and_reports_every_gap(install) -> None:
    hub = _hub(install, capacity=2)
    first = hub.publish("config.revision_changed", {"config_revision": None})
    assert first["event_id"] == "ev_0a0b0c0d_1"
    assert hub.resume(None) == (1, None)
    assert hub.resume("ev_0a0b0c0d_1") == (1, None)
    assert hub.resume("ev_0a0b0c0d_0") == (0, None)
    for _ in range(3):
        hub.publish("config.revision_changed", {"config_revision": None})
    # kept: 3 and 4; resuming from 1 lost 2
    start, gap = hub.resume("ev_0a0b0c0d_1")
    assert start == 4 and gap["gap"] == {"from_event_id": "ev_0a0b0c0d_2", "to_event_id": "ev_0a0b0c0d_2",
                                         "reason": "retention_evicted"}
    assert hub.resume("ev_0a0b0c0d_2") == (2, None)
    _, gap = hub.resume("ev_ffffffff_9")
    assert gap["gap"]["reason"] == "control_plane_restarted" and gap["gap"]["from_event_id"] == "ev_ffffffff_10"
    for bogus in ("ev_0a0b0c0d_99", "nonsense", ""):
        _, gap = hub.resume(bogus)
        assert gap["gap"]["reason"] == "unknown"
    # a gap carries the newest id and is never buffered
    _assert_clean(gap)
    assert gap["event_id"] == "ev_0a0b0c0d_4" and gap["topic"] is None
    assert [seq for seq, _ in hub.wait(2, 0)[0]] == [3, 4]


def test_a_stream_that_fell_behind_gets_a_gap_and_the_kept_events(install) -> None:
    hub = _hub(install, capacity=2)
    for _ in range(4):
        hub.publish("config.revision_changed", {"config_revision": None})
    events, gap = hub.wait(0, 0)
    assert gap["gap"]["reason"] == "client_too_slow"
    assert [seq for seq, _ in events] == [3, 4]
    assert hub.wait(4, 0) == ([], None)


def test_watching_runs_only_while_a_stream_is_open(install) -> None:
    hub = _hub(install, interval=0.02, max_streams=1)
    assert hub.acquire() and not hub.acquire()
    deadline = time.monotonic() + 5
    while not hub._facts and time.monotonic() < deadline:
        time.sleep(0.02)  # the baseline
    _write_state(install)
    deadline = time.monotonic() + 5
    while hub.head == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    hub.release()
    deadline = time.monotonic() + 5
    while hub._thread is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert hub._thread is None
    assert hub.head > 0
    # A change made while nobody watched is still published on return.
    _write_state(install, generation=2)
    before = hub.head
    assert hub.acquire()
    deadline = time.monotonic() + 5
    while hub.head == before and time.monotonic() < deadline:
        time.sleep(0.02)
    hub.release()
    assert hub.head > before


# ------------------------------------------------------------- the route

@pytest.fixture
def live(install, monkeypatch):
    monkeypatch.setattr(server_module, "_EVENTS_PING_SECONDS", 0.2)
    monkeypatch.setattr(server_module, "_EVENTS_WAIT_SECONDS", 0.05)
    clock = Clock()
    model = _model(install, clock)
    plane = ControlPlane(model, clock=clock, events=EventHub(model, clock=clock, interval=0.05, max_streams=2))
    thread = threading.Thread(target=plane.serve_forever, daemon=True)
    thread.start()
    plane.test_clock = clock
    yield plane
    plane.close()
    thread.join(5)


class Stream:
    def __init__(self, plane: ControlPlane, headers: dict[str, str], path: str = "/api/v1/events") -> None:
        self.connection = http.client.HTTPConnection("127.0.0.1", plane.port, timeout=5)
        self.connection.request("GET", path, headers={"Host": f"127.0.0.1:{plane.port}", **headers})
        self.response = self.connection.getresponse()

    def frames(self, until, limit: float = 5.0) -> list[dict]:
        """Read frames until ``until(frames)`` holds; returns comments and events alike."""

        frames, current = [], {}
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            line = self.response.fp.readline().decode("utf-8")
            if not line:
                break
            line = line.rstrip("\n")
            if line == "":
                if current:
                    frames.append(current)
                    current = {}
                    if until(frames):
                        return frames
                continue
            name, _, value = line.partition(":")
            current[name or "comment"] = value.lstrip(" ")
        return frames

    def close(self) -> None:
        self.connection.close()


def _events(frames: list[dict]) -> list[dict]:
    return [json.loads(f["data"]) for f in frames if "data" in f]


def test_stream_needs_the_session_and_the_site_guard(live) -> None:
    status, _, body = _call(live, "GET", "/api/v1/events")
    assert status == 401 and json.loads(body)["errors"][0]["code"] == "SESSION_REQUIRED"
    cookie = _session(live)
    status, _, body = _call(live, "GET", "/api/v1/events", {**cookie, "Sec-Fetch-Site": "cross-site"})
    assert status == 403 and json.loads(body)["errors"][0]["code"] == "ORIGIN_REJECTED"
    for query in ("?topics=runtime,runtime", "?topics=nope", "?topics=", "?since=1", "?topics=a&topics=b"):
        status, _, body = _call(live, "GET", "/api/v1/events" + query, cookie)
        assert status == 400 and json.loads(body)["errors"][0]["code"] == "INVALID_REQUEST", query


def test_stream_pushes_runtime_and_config_changes_and_pings(live, install) -> None:
    cookie = _session(live)
    boot = json.loads(_call(live, "GET", "/api/v1/bootstrap", cookie)[2])
    assert boot["data"]["ui"]["sse_supported"] is True
    stream = Stream(live, cookie)
    try:
        headers = {k.lower(): v for k, v in stream.response.getheaders()}
        assert stream.response.status == 200
        assert headers["content-type"] == "text/event-stream; charset=utf-8"
        assert headers["cache-control"] == "no-store" and "content-length" not in headers
        first = stream.frames(lambda f: len(f) >= 1)
        assert first[0] == {"retry": "3000"}
        time.sleep(0.2)  # let the observer take its baseline
        _write_state(install)
        _set_local(install, defaultAgent="codex")
        frames = stream.frames(lambda f: {"runtime.state_changed", "config.revision_changed"}
                               <= {e["type"] for e in _events(f)} and any("comment" in x for x in f))
        events = _events(frames)
        assert {"runtime.state_changed", "config.revision_changed"} <= {e["type"] for e in events}
        assert any(f.get("comment") == "ping" for f in frames)
        for frame, event in zip([f for f in frames if "data" in f], events):
            assert frame["id"] == event["event_id"]
            _assert_clean(event)
    finally:
        stream.close()


def test_stream_resumes_after_the_last_event_and_filters_topics(live, install) -> None:
    cookie = _session(live)
    live.events.publish("config.revision_changed", {"config_revision": None})
    live.events.publish("tunnel.state_changed", {"tunnel_state": "verified", "reason_code": None})
    first_id = f"ev_{live.events.epoch}_1"
    stream = Stream(live, {**cookie, "Last-Event-ID": first_id}, "/api/v1/events?topics=runtime")
    try:
        events = _events(stream.frames(lambda f: len(_events(f)) >= 1))
        assert [e["type"] for e in events] == ["tunnel.state_changed"]
    finally:
        stream.close()
    stream = Stream(live, {**cookie, "Last-Event-ID": "ev_ffffffff_3"})
    try:
        events = _events(stream.frames(lambda f: len(_events(f)) >= 1))
        assert events[0]["type"] == "event_gap" and events[0]["gap"]["reason"] == "control_plane_restarted"
    finally:
        stream.close()


def test_streams_are_capped_and_end_when_the_session_does(live) -> None:
    cookie = _session(live)
    streams = [Stream(live, cookie), Stream(live, cookie)]
    try:
        for stream in streams:
            stream.frames(lambda f: len(f) >= 1)
        status, _, body = _call(live, "GET", "/api/v1/events", cookie)
        assert status == 429 and json.loads(body)["errors"][0]["code"] == "RATE_LIMITED"
        live.test_clock.now += contract.SESSION_IDLE_SECONDS + 1
        for stream in streams:
            stream.frames(lambda f: False, limit=3)  # reads until the server closes
            assert stream.response.fp.readline() == b""
    finally:
        for stream in streams:
            stream.close()
    status, _, body = _call(live, "GET", "/api/v1/events", cookie)
    assert status == 401


def test_closing_the_plane_ends_open_streams(install) -> None:
    clock = Clock()
    model = _model(install, clock)
    plane = ControlPlane(model, clock=clock, events=EventHub(model, clock=clock, interval=0.05))
    thread = threading.Thread(target=plane.serve_forever, daemon=True)
    thread.start()
    stream = Stream(plane, _session(plane))
    stream.frames(lambda f: len(f) >= 1)
    started = time.monotonic()
    plane.close()
    thread.join(5)
    assert time.monotonic() - started < 4
    stream.close()


def test_closing_the_plane_frees_a_stream_stuck_writing(install) -> None:
    # A page that stopped reading: the socket buffers fill and the handler blocks in write().
    clock = Clock()
    model = _model(install, clock)
    hub = EventHub(model, clock=clock, interval=0.05)
    plane = ControlPlane(model, clock=clock, events=hub)
    thread = threading.Thread(target=plane.serve_forever, daemon=True)
    thread.start()
    cookie = _session(plane)
    connection = http.client.HTTPConnection("127.0.0.1", plane.port, timeout=5)
    connection.connect()
    connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    connection.request("GET", "/api/v1/events", headers={"Host": f"127.0.0.1:{plane.port}", **cookie})
    try:
        deadline = time.monotonic() + 5
        while hub._streams == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        bulky = {"config_revision": "x" * 60}
        for _ in range(20):  # megabytes the client never reads
            for _ in range(200):
                hub.publish("config.revision_changed", bulky)
            time.sleep(0.05)
        started = time.monotonic()
        plane.close()
        thread.join(5)
        deadline = time.monotonic() + 3
        while hub._streams and time.monotonic() < deadline:
            time.sleep(0.02)
        assert hub._streams == 0
        assert time.monotonic() - started < 3
    finally:
        connection.close()
