"""Live hints for the web UI, derived by watching the read model (C2-8a).

The control plane has no hook into the MCP service, so nothing here is
forwarded: one observer thread re-reads the same facts the REST routes serve
and publishes an event when a state or reason code changes. Events carry
states and reason codes only; the page re-reads REST for anything it shows.

Event ids are ``ev_<epoch>_<seq>``: the epoch is random per control-plane
start, so a stream resumed across a restart can always tell. Only the last
``capacity`` events are kept, in memory; a stream that falls behind them, or
resumes from an id this start cannot place, gets an ``event_gap`` and carries
on from the newest event.
"""
from __future__ import annotations

from collections import deque
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable

from . import contract, schemas
from .read_model import ConfigUnavailable, HistoryUnavailable, ReadModel, Snapshot

INTERVAL_SECONDS = 1.0
STORAGE_EVERY = 5            # storage health is read every fifth round
REQUESTS_EVERY = 2           # the recent requests window every second round
REQUESTS_WINDOW = 20         # newest requests watched; the page lists more over REST
# Which event a request's new state is announced as; accepted only ever arrives new.
_REQUEST_EVENT = {"running": "request.running", "cancel_requested": "request.cancel_requested",
                  "outcome_unknown": "request.state_unknown",
                  **{state: "request.result_available" for state in contract.TERMINAL_REQUEST_STATES
                     if state != "outcome_unknown"}}
CAPACITY = 256
MAX_STREAMS = 4
_EVENT_ID = re.compile(r"ev_([0-9a-f]{8})_([0-9]{1,19})\Z")


def _runtime_facts(snapshot: Snapshot) -> dict[str, tuple[str, dict[str, Any]]]:
    """Fingerprint -> event per runtime fact; time stamps never count as a change."""

    observed = snapshot.runtime
    service, tunnel = observed.service, observed.tunnel
    roundtrip, active = observed.mcp_roundtrip, observed.active_config
    return {
        "runtime.state_changed": ((service["state"], service["reason_code"], observed.generation),
                                  {"service_state": service["state"], "reason_code": service["reason_code"],
                                   "generation": observed.generation}),
        "tunnel.state_changed": ((tunnel["state"], tunnel["reason_code"]),
                                 {"tunnel_state": tunnel["state"], "reason_code": tunnel["reason_code"]}),
        "runtime.health_changed": ((roundtrip["state"], roundtrip["reason_code"], active["state"], active["reason_code"]),
                                   {"mcp_roundtrip_state": roundtrip["state"], "active_config_state": active["state"]}),
        "config.revision_changed": ((snapshot.config_revision,), {"config_revision": snapshot.config_revision}),
    }


class EventHub:
    def __init__(self, read_model: ReadModel, *, clock: Callable[[], float] = time.time,
                 interval: float = INTERVAL_SECONDS, capacity: int = CAPACITY,
                 max_streams: int = MAX_STREAMS, epoch: str | None = None) -> None:
        self.read_model = read_model
        self.clock = clock
        self.interval = interval
        self.max_streams = max_streams
        self.epoch = epoch or secrets.token_hex(4)
        self._buffer: deque[tuple[int, dict[str, Any]]] = deque(maxlen=capacity)
        self._seq = 0
        self._changed = threading.Condition()
        self._streams = 0
        self._thread: threading.Thread | None = None
        self._request_thread: threading.Thread | None = None
        self._closed = False
        self._closing = threading.Event()  # wakes sleeping watchers on close only
        # Last published fingerprint per event type; kept while no stream
        # watches, so a change made meanwhile is still published on return.
        self._facts: dict[str, Any] = {}
        self._generation: str | None = None
        self._rounds = 0
        # First readings: facts read once, the requests window tried once.
        # Streams wait for both; a baseline that lands later than that wait
        # sends every stream a gap, since the page's catch-up read may predate it.
        self._facts_ready = False
        self._requests_tried = False
        self._released_early = False
        # request_id -> state for the recent window; None until a window was read.
        self._requests: dict[str, str] | None = None

    # ------------------------------------------------------------ streams

    def acquire(self) -> bool:
        """Count one more open stream and start watching; False over the limit."""

        with self._changed:
            if self._closed or self._streams >= self.max_streams:
                return False
            self._streams += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, args=(self.observe, self.interval, "_thread"),
                                                name="control-events", daemon=True)
                self._thread.start()
            if self._request_thread is None or not self._request_thread.is_alive():
                self._request_thread = threading.Thread(
                    target=self._loop, args=(self.observe_requests, self.interval * REQUESTS_EVERY, "_request_thread"),
                    name="control-events-requests", daemon=True)
                self._request_thread.start()
            return True

    def release(self) -> None:
        with self._changed:
            self._streams -= 1

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._closing.set()

    def ready(self, timeout: float) -> bool:
        """Wait until the observers hold their baselines, so a REST read after this is covered.

        On a timeout the stream goes ahead anyway, and the late baseline sends a gap.
        """

        with self._changed:
            done = self._changed.wait_for(
                lambda: (self._facts_ready and self._requests_tried) or self._closed, timeout)
            if not done:
                self._released_early = True
            return done

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def head(self) -> int:
        with self._changed:
            return self._seq

    def resume(self, last_event_id: str | None) -> tuple[int, dict[str, Any] | None]:
        """Where a new stream starts, and the gap to send first, if any."""

        with self._changed:
            head = self._seq
            if last_event_id is None:
                return head, None
            match = _EVENT_ID.fullmatch(last_event_id)
            if match is None:
                return head, self._gap(None, None, "unknown")
            epoch, seq = match.group(1), int(match.group(2))
            if epoch != self.epoch:
                follows = f"ev_{epoch}_{seq + 1}"
                return head, self._gap(follows if _EVENT_ID.fullmatch(follows) else None, None,
                                       "control_plane_restarted")
            if seq > head:
                return head, self._gap(None, None, "unknown")
            # Nothing buffered means nothing was ever published.
            oldest = self._buffer[0][0] if self._buffer else None
            if oldest is not None and seq < oldest - 1:
                return head, self._gap(f"ev_{self.epoch}_{seq + 1}", f"ev_{self.epoch}_{oldest - 1}",
                                       "retention_evicted")
            return seq, None

    def wait(self, after: int, timeout: float) -> tuple[list[tuple[int, dict[str, Any]]], dict[str, Any] | None]:
        """Events newer than ``after``; when some were already dropped, a gap and every kept event."""

        with self._changed:
            if self._seq <= after and not self._closed:
                self._changed.wait(timeout)
            oldest = self._buffer[0][0] if self._buffer else None
            if oldest is not None and after < oldest - 1:
                gap = self._gap(f"ev_{self.epoch}_{after + 1}", f"ev_{self.epoch}_{oldest - 1}", "client_too_slow")
                return list(self._buffer), gap
            return [(seq, event) for seq, event in self._buffer if seq > after], None

    # ----------------------------------------------------------- watching

    def _loop(self, step: Callable[[], Any], interval: float, slot: str) -> None:
        """Run ``step`` every ``interval`` while a stream is open; clears ``slot`` on the way out."""

        while True:
            with self._changed:
                if self._closed or self._streams <= 0:
                    setattr(self, slot, None)
                    return
            try:
                step()
            except Exception as exc:  # keep watching; the text stays local
                print(f"control-api: event round failed {type(exc).__name__}", file=sys.stderr)
            self._closing.wait(interval)

    def _settle(self, *, facts: bool = False, requests: bool = False, request_baseline: bool = False) -> None:
        """Record a first reading; when a baseline lands after streams were already
        told to go ahead, every stream gets one gap so the page re-reads REST."""

        with self._changed:
            was = self._facts_ready and self._requests_tried
            self._facts_ready |= facts
            self._requests_tried |= requests
            now = self._facts_ready and self._requests_tried
            if (now and not was and self._released_early) or (request_baseline and was):
                self._released_early = False
                self._broadcast_gap()
            self._changed.notify_all()

    def observe(self) -> list[dict[str, Any]]:
        """One round of runtime, config and storage facts: publish what changed, return the new events."""

        try:
            snapshot = self.read_model.snapshot()
        except ConfigUnavailable:
            # REST answers 422 meanwhile. Unreadable is a config state of its
            # own, so the page resyncs both when it breaks and when it reads again.
            snapshot = None
            facts = {"config.revision_changed": (("unreadable",), {"config_revision": None})}
        if snapshot is not None:
            facts = _runtime_facts(snapshot)
            if self._rounds % STORAGE_EVERY == 0:
                storage = self.read_model.storage(snapshot)
                facts["storage.health_changed"] = ((storage["enabled"], storage["state"], storage["reason_code"]),
                                                   {"storage_state": storage["state"],
                                                    "reason_code": storage["reason_code"]})
            self._rounds += 1
            self._generation = snapshot.runtime.generation
        published = []
        for kind, (fingerprint, data) in facts.items():
            seen = kind in self._facts
            if seen and self._facts[kind] == fingerprint:
                continue
            self._facts[kind] = fingerprint
            if seen:  # the first reading is the baseline the page already loaded over REST
                event = self.publish(kind, data)
                if event is not None:
                    published.append(event)
        self._settle(facts=True)
        return published

    def observe_requests(self) -> list[dict[str, Any]]:
        """One read of the recent requests window, on its own thread so a slow history never holds up the facts."""

        try:
            window = self._window(self.read_model.snapshot())
        except ConfigUnavailable:
            window = None
        first = window is not None and self._requests is None
        published = self._request_changes(window) if window is not None else []
        self._settle(requests=True, request_baseline=first)
        return published

    def _window(self, snapshot: Snapshot) -> list[dict[str, Any]] | None:
        """The newest requests, or None when they cannot be read this round (nothing is inferred then)."""

        try:
            return self.read_model.requests(snapshot, limit=REQUESTS_WINDOW)["items"]
        except HistoryUnavailable:
            return None
        except Exception as exc:  # runtime and config facts still publish; the text stays local
            print(f"control-api: request window failed {type(exc).__name__}", file=sys.stderr)
            return None

    def _request_changes(self, window: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """New requests and state changes in the window since the last one read.

        A request that left the window is forgotten, not reported: only newer
        ones push it out, and those are announced themselves.
        """

        before, now = self._requests, {item["request_id"]: item for item in window}
        self._requests = {request_id: item["state"] for request_id, item in now.items()}
        if before is None:
            return []  # the baseline, like every other fact
        published = []
        for request_id, item in reversed(now.items()):  # oldest first
            state = item["state"]
            if request_id not in before:
                kind, data = "request.received", {"tool": item["tool"], "state": state}
            elif before[request_id] != state and state in _REQUEST_EVENT:
                kind, data = _REQUEST_EVENT[state], {"state": state}
            else:
                continue
            event = self.publish(kind, data, request_id=request_id)
            if event is not None:
                published.append(event)
        return published

    # ---------------------------------------------------------- publishing

    def _event(self, seq: int, kind: str, data: dict[str, Any], gap: dict[str, Any] | None,
               request_id: str | None = None) -> dict[str, Any] | None:
        event = {"event_id": f"ev_{self.epoch}_{seq}", "topic": contract.EVENT_TYPES[kind], "type": kind,
                 "occurred_at": contract.utc_timestamp(self.clock()), "instance_generation": self._generation,
                 "request_id": request_id, "stream_seq": None, "data": data, "gap": gap}
        problems = schemas.validate("ControlEvent", event)
        if problems:
            print(f"control-api: dropped event {kind} that broke the contract", file=sys.stderr)
            return None
        return event

    def publish(self, kind: str, data: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any] | None:
        with self._changed:
            event = self._event(self._seq + 1, kind, data, None, request_id)
            if event is None:
                return None
            self._seq += 1
            self._buffer.append((self._seq, event))
            self._changed.notify_all()
            return event

    def _broadcast_gap(self) -> None:
        """A gap every stream receives, buffered like any event (caller holds the lock)."""

        event = self._event(self._seq + 1, "event_gap", {},
                            {"from_event_id": None, "to_event_id": None, "reason": "unknown"})
        if event is not None:
            self._seq += 1
            self._buffer.append((self._seq, event))

    def _gap(self, first: str | None, last: str | None, reason: str) -> dict[str, Any]:
        """A gap for one stream only, never buffered (caller holds the lock).

        It carries the id of the newest event, so a stream that resumes from
        it continues exactly where the gap left it and other streams never
        see a hole in the sequence.
        """

        return self._event(self._seq, "event_gap", {},
                           {"from_event_id": first, "to_event_id": last, "reason": reason})
