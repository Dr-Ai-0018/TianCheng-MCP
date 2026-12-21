"""Loopback HTTP server for the read-only control plane.

Serves the web UI (``GET /`` carries the per-start nonce; the static assets
under ``web/`` except the dev-only fixture bundle), ``POST /api/v1/session``
(nonce -> HttpOnly cookie), ``GET /api/v1/bootstrap``, ``GET /api/v1/runtime``,
``GET /api/v1/environment``, ``GET /api/v1/dashboard``, ``GET /api/v1/presets``,
``GET /api/v1/diagnostics/summary``, ``GET /api/v1/settings/catalog``, ``GET /api/v1/requests`` (``cursor``, ``limit``) and ``GET /api/v1/requests/{request_id}``.  Everything
else is ``UNKNOWN_ROUTE``.  The server binds 127.0.0.1 only, sends no CORS headers,
checks Host (DNS rebinding), Origin and Sec-Fetch-Site on every request, and
validates every response against the frozen contract before sending it; a
response that would break the contract becomes ``INTERNAL_ERROR`` instead.
"""
from __future__ import annotations

from collections import deque
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import sys
import threading
import time
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import contract, diagnostics, launch_view, schemas
from .events import EventHub
from .read_model import ConfigUnavailable, HistoryUnavailable, ReadModel

_READ_ROUTES = {f"/api/v1/{name}": name for name in (
    "bootstrap", "runtime", "environment", "dashboard", "requests", "connection", "presets", "launches")}
_READ_ROUTES["/api/v1/diagnostics/summary"] = "diagnostics"
_READ_ROUTES["/api/v1/settings/catalog"] = "settings"

HOST = "127.0.0.1"
_MAX_SESSIONS = 16
_MAX_BODY_BYTES = 1024
_REQUEST_LIMIT = (240, 60.0)        # requests per window, seconds
_HANDSHAKE_FAILURE_LIMIT = (10, 60.0)
_SAFE_FETCH_SITES = {"same-origin", "none"}
_COMMON_HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY", "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

_WEB_ROOT = Path(__file__).with_name("web")
# Dev-only data: the fixture bundle is never served, so a page from the
# control plane cannot switch itself to sample data.
_WEB_EXCLUDED = {"fixtures.mjs"}
_WEB_TYPES = {".html": "text/html; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
              ".css": "text/css; charset=utf-8"}
_SESSION_SLOT = b"<!-- tc:session -->"
_PAGE_DEFAULT, _PAGE_MAX = 50, 200
_DIGITS = re.compile(r"[0-9]{1,3}\Z")
_EVENTS_ROUTE = contract.API_BASE + "/events"
_EVENTS_RETRY_MS = 3000
_EVENTS_PING_SECONDS = 15.0
_EVENTS_WAIT_SECONDS = 1.0        # how soon a stream notices shutdown or a dead session
_EVENTS_WRITE_TIMEOUT = 30.0
_EVENTS_READY_SECONDS = 5.0        # longest a new stream waits for the observer's first reading


def _web_assets(root: Path = _WEB_ROOT) -> dict[str, tuple[bytes, str]]:
    """Published path -> (bytes, content type), read once at start-up."""

    assets = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_file() and path.suffix in _WEB_TYPES and relative not in _WEB_EXCLUDED:
            assets["/" + relative] = (path.read_bytes(), _WEB_TYPES[path.suffix])
    return assets


class _Window:
    def __init__(self, limit: tuple[int, float]) -> None:
        self.count, self.seconds = limit
        self.hits: deque[float] = deque()

    def retry_after(self, now: float, *, record: bool = True) -> int | None:
        while self.hits and self.hits[0] <= now - self.seconds:
            self.hits.popleft()
        if len(self.hits) >= self.count:
            return max(1, int((self.hits[0] + self.seconds - now) * 1000))
        if record:
            self.hits.append(now)
        return None


class _Reject(Exception):
    def __init__(self, code: str, *, reason: str | None = None, retry_after_ms: int | None = None) -> None:
        super().__init__(code)
        self.code, self.reason, self.retry_after_ms = code, reason, retry_after_ms


class ControlPlane:
    def __init__(self, read_model: ReadModel, *, port: int = 0, clock=time.time,
                 events: EventHub | None = None) -> None:
        self.read_model = read_model
        self.clock = clock
        self.events = events or EventHub(read_model, clock=clock)
        self._nonce = secrets.token_urlsafe(32)
        self.assets = _web_assets()
        self._sessions: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()
        self._requests = _Window(_REQUEST_LIMIT)
        self._failures = _Window(_HANDSHAKE_FAILURE_LIMIT)
        self.httpd = ThreadingHTTPServer((HOST, port), _handler(self))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.cookie = f"{contract.SESSION_COOKIE}_{self.port}"
        self.origins = {f"http://{HOST}:{self.port}", f"http://localhost:{self.port}"}
        self.hosts = {f"{HOST}:{self.port}", f"localhost:{self.port}"}

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}/"

    def page(self) -> bytes:
        """The UI shell with this start's nonce in its meta slot (never in a URL or header)."""

        meta = f'<meta name="{contract.NONCE_META_NAME}" content="{self._nonce}">'.encode("ascii")
        return self.assets["/index.html"][0].replace(_SESSION_SLOT, meta, 1)

    def serve_forever(self) -> None:
        self.httpd.serve_forever(poll_interval=0.2)

    def close(self) -> None:
        self.events.close()  # open streams end within one wait, writing or not
        self.httpd.shutdown()
        self.httpd.server_close()

    # ------------------------------------------------------------ sessions

    def _session_expiry(self, created: float, seen: float) -> float:
        return min(seen + contract.SESSION_IDLE_SECONDS, created + contract.SESSION_MAX_SECONDS)

    def ui_session(self, token: str) -> dict[str, Any]:
        created, seen = self._sessions[token]
        return {"mode": "same_origin_cookie", "established": True,
                "expires_at": contract.utc_timestamp(self._session_expiry(created, seen)),
                "write_headers": list(contract.WRITE_HEADERS), "nonce_delivery": "html_meta",
                "handshake_route": contract.SESSION_ROUTE,
                "idle_timeout_ms": contract.SESSION_IDLE_SECONDS * 1000}

    def open_session(self, presented: str | None) -> str:
        now = self.clock()
        with self._lock:
            if (retry := self._failures.retry_after(now, record=False)) is not None:
                raise _Reject("RATE_LIMITED", retry_after_ms=retry)
            if not presented or not hmac.compare_digest(presented.encode(), self._nonce.encode()):
                self._failures.retry_after(now)
                raise _Reject("NONCE_INVALID")
            if len(self._sessions) >= _MAX_SESSIONS:
                del self._sessions[min(self._sessions, key=lambda t: self._sessions[t][1])]
            token = secrets.token_urlsafe(32)
            self._sessions[token] = (now, now)
            return token

    def touch_session(self, token: str | None) -> str:
        now = self.clock()
        with self._lock:
            if not token or token not in self._sessions:
                raise _Reject("SESSION_REQUIRED")
            created, seen = self._sessions[token]
            if now >= self._session_expiry(created, seen):
                del self._sessions[token]
                raise _Reject("SESSION_EXPIRED")
            self._sessions[token] = (created, now)
            return token

    def admit(self) -> None:
        with self._lock:
            if (retry := self._requests.retry_after(self.clock())) is not None:
                raise _Reject("RATE_LIMITED", retry_after_ms=retry)

    # ------------------------------------------------------------ envelope

    def envelope(self, dto: str | None, data: Any, *, server_revision: str | None = None,
                 warnings: list[dict[str, Any]] | None = None,
                 error: _Reject | None = None) -> tuple[int, dict[str, Any]]:
        errors = []
        if error is not None:
            details = {"reason": error.reason} if error.reason else None
            errors = [contract.error_item(error.code, details=details, retry_after_ms=error.retry_after_ms)]
        body = contract.envelope(data, trace_id="trc_" + secrets.token_hex(16), server_revision=server_revision,
                                 generated_at=contract.utc_timestamp(self.clock()), warnings=warnings,
                                 errors=errors)
        problems = schemas.validate("Envelope", body)
        if dto is not None and not problems:
            problems = schemas.validate(dto, data)
        if problems:
            print(f"control-api: response broke the contract at {problems[0].split(':', 1)[0]}", file=sys.stderr)
            return self.envelope(None, None, error=_Reject("INTERNAL_ERROR"))
        return (contract.http_status(error.code) if error else 200), body


def _handler(plane: ControlPlane) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "TianChengControl"
        sys_version = ""
        timeout = 10

        # ---------------------------------------------------------- output

        def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            for name, value in {**_COMMON_HEADERS, "Content-Type": content_type,
                                "Content-Length": str(len(body)), **(extra or {})}.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, body: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(status, raw, "application/json; charset=utf-8", extra)

        def _reject(self, error: _Reject) -> None:
            self._json(*plane.envelope(None, None, error=error))

        def log_request(self, code: Any = "-", size: Any = "-") -> None:
            # Path only: no query string, headers or cookies reach the log.
            print(f"control-api: {self.command} {urlsplit(self.path).path} {code}", file=sys.stderr)

        def log_error(self, *args: Any) -> None:
            pass

        # ---------------------------------------------------------- checks

        def _guard(self) -> None:
            if self.headers.get("Host") not in plane.hosts:
                raise _Reject("ORIGIN_REJECTED", reason="host_not_allowed")
            origin = self.headers.get("Origin")
            if origin is not None and origin not in plane.origins:
                raise _Reject("ORIGIN_REJECTED", reason="origin_not_allowed")
            site = self.headers.get("Sec-Fetch-Site")
            # Extension/link navigation can be cross-site even when a user opens
            # our loopback homepage. Permit only that top-level document entry;
            # assets, session creation and every API route keep the site guard.
            page_navigation = (
                self.command == "GET" and urlsplit(self.path).path == "/"
                and site in ("same-site", "cross-site")
                and self.headers.get("Sec-Fetch-Mode") == "navigate"
                and self.headers.get("Sec-Fetch-Dest") == "document"
                and self.headers.get("Sec-Fetch-User") == "?1"
            )
            if site is not None and site not in _SAFE_FETCH_SITES and not page_navigation:
                raise _Reject("ORIGIN_REJECTED", reason="cross_site_request")
            plane.admit()

        def _cookie(self) -> str | None:
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == plane.cookie:
                    return value
            return None

        # --------------------------------------------------------- routing
        def _dispatch(self) -> None:
            try:
                self._guard()
                path = urlsplit(self.path).path
                route = (self.command, path)
                if route == ("GET", "/"):
                    return self._send(200, plane.page(), _WEB_TYPES[".html"], {"Content-Security-Policy": _CSP})
                if self.command == "GET" and path in plane.assets and path != "/index.html":
                    return self._send(200, *plane.assets[path])
                if route == ("POST", contract.SESSION_ROUTE):
                    return self._open_session()
                if self.command == "GET" and path in _READ_ROUTES:
                    return self._read(_READ_ROUTES[path])
                if route == ("GET", _EVENTS_ROUTE):
                    return self._events()
                for prefix, name in (("/api/v1/requests/", "request"), ("/api/v1/launches/", "launch")):
                    if self.command == "GET" and path.startswith(prefix) and "/" not in path[len(prefix):]:
                        return self._read(name, path[len(prefix):])
                raise _Reject("UNKNOWN_ROUTE")
            except _Reject as error:
                self._reject(error)
            except Exception as exc:  # never leak a traceback or exception text
                print(f"control-api: internal error {type(exc).__name__}", file=sys.stderr)
                self._reject(_Reject("INTERNAL_ERROR"))

        def _open_session(self) -> None:
            if self.headers.get("Origin") not in plane.origins:
                raise _Reject("ORIGIN_REJECTED", reason="origin_required")
            length = self.headers.get("Content-Length") or "0"
            if not length.isdigit() or int(length) > _MAX_BODY_BYTES:
                raise _Reject("INVALID_REQUEST")
            self.rfile.read(int(length))
            token = plane.open_session(self.headers.get(contract.WRITE_HEADERS[0]))
            cookie = f"{plane.cookie}={token}; HttpOnly; SameSite=Strict; Path={contract.API_BASE}"
            self._json(*plane.envelope("UiSession", plane.ui_session(token)), {"Set-Cookie": cookie})

        def _page_query(self) -> dict[str, Any]:
            """``cursor`` and ``limit`` only, each at most once; anything else is rejected."""

            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if set(query) - {"cursor", "limit"} or any(len(v) != 1 for v in query.values()):
                raise _Reject("INVALID_REQUEST")
            limit = query.get("limit", [str(_PAGE_DEFAULT)])[0]
            if not _DIGITS.fullmatch(limit) or not 1 <= int(limit) <= _PAGE_MAX:
                raise _Reject("INVALID_REQUEST")
            return {"cursor": query.get("cursor", [None])[0], "limit": int(limit)}

        def _topics(self) -> set[str]:
            """``topics`` at most once, a comma list of known topics without repeats; nothing else."""

            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if set(query) - {"topics"} or any(len(v) != 1 for v in query.values()):
                raise _Reject("INVALID_REQUEST")
            if "topics" not in query:
                return set(contract.EVENT_TOPICS)
            names = query["topics"][0].split(",")
            if len(set(names)) != len(names) or not set(names) <= set(contract.EVENT_TOPICS):
                raise _Reject("INVALID_REQUEST")
            return set(names)

        def _frame(self, event: dict[str, Any]) -> bytes:
            data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            return f"id: {event['event_id']}\ndata: {data}\n\n".encode("utf-8")

        def _stream_write(self, data: bytes, hub: EventHub) -> None:
            """Write in short waits so a closing plane is noticed; a page that reads nothing for
            the whole write timeout is dropped. The socket times out after one wait."""

            view = memoryview(data)
            deadline = time.monotonic() + _EVENTS_WRITE_TIMEOUT
            while view:
                if hub.closed or time.monotonic() >= deadline:
                    raise ConnectionAbortedError
                try:
                    view = view[self.connection.send(view):]
                except TimeoutError:
                    continue

        def _events(self) -> None:
            """Server-sent events (C2-8a): hints to re-read REST, never facts on their own."""

            token = plane.touch_session(self._cookie())
            topics = self._topics()
            hub = plane.events
            if not hub.acquire():
                raise _Reject("RATE_LIMITED", reason="too_many_streams", retry_after_ms=_EVENTS_RETRY_MS)
            try:
                # The page catches up over REST once the stream opens, so the
                # observer's baseline has to exist before that read.
                hub.ready(_EVENTS_READY_SECONDS)
                after, gap = hub.resume(self.headers.get("Last-Event-ID"))
                self.send_response(200)
                for name, value in {**_COMMON_HEADERS, "Content-Type": "text/event-stream; charset=utf-8"}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.flush()
                self.connection.settimeout(_EVENTS_WAIT_SECONDS)
                first = f"retry: {_EVENTS_RETRY_MS}\n\n".encode("ascii")
                self._stream_write(first + (self._frame(gap) if gap is not None else b""), hub)
                ping = time.monotonic() + _EVENTS_PING_SECONDS
                while not hub.closed:
                    events, gap = hub.wait(after, _EVENTS_WAIT_SECONDS)
                    if hub.closed:
                        break
                    out = [self._frame(gap)] if gap is not None else []
                    for seq, event in events:
                        if event["topic"] in topics:
                            out.append(self._frame(event))
                        after = seq
                    if time.monotonic() >= ping:
                        ping = time.monotonic() + _EVENTS_PING_SECONDS
                        out.append(b": ping\n\n")
                        try:
                            plane.touch_session(token)  # an open stream counts as use, like polling
                        except _Reject:
                            break  # the browser reconnects and gets the session error over JSON
                    if out:
                        self._stream_write(b"".join(out), hub)
            except OSError:
                pass  # the page went away, stopped reading, or the plane closed
            finally:
                hub.release()
                self.close_connection = True

        def _read(self, name: str, request_id: str | None = None) -> None:
            token = plane.touch_session(self._cookie())
            page = self._page_query() if name == "requests" else None
            try:
                snapshot = plane.read_model.snapshot()
            except ConfigUnavailable:
                raise _Reject("CONFIG_VALIDATION_FAILED", reason="launcher_config_unreadable") from None
            notes: list[dict[str, Any]] = []  # warnings about the request sources
            model = plane.read_model
            dto, read = {
                "bootstrap": ("Bootstrap", lambda: model.bootstrap(snapshot, plane.ui_session(token))),
                "environment": ("Environment", lambda: model.environment(snapshot)),
                "connection": ("Connection", lambda: model.connection(snapshot, warnings=notes)),
                "diagnostics": ("DiagnosticSummary", lambda: diagnostics.summary(model, snapshot)),
                "presets": ("PresetCatalog", lambda: model.presets(snapshot)),
                "settings": ("SettingsCatalog", lambda: model.settings_catalog(snapshot)),
                "dashboard": ("Dashboard", lambda: model.dashboard(snapshot, warnings=notes)),
                "requests": ("RequestPage", lambda: model.requests(snapshot, **page, warnings=notes)),
                "request": ("RequestDetail", lambda: model.request(snapshot, request_id, warnings=notes)),
                "launches": ("LaunchPage", lambda: launch_view.page(model, snapshot, notes)),
                "launch": ("LaunchDetail", lambda: launch_view.detail(model, snapshot, request_id, notes)),
            }.get(name, ("Runtime", lambda: model.runtime(snapshot)))
            try:
                data = read()
            except (HistoryUnavailable, launch_view.LaunchesUnavailable) as missing:
                raise _Reject(missing.code, reason=missing.reason) from None
            except ConfigUnavailable:
                raise _Reject("CONFIG_VALIDATION_FAILED", reason="launcher_config_unreadable") from None
            partial = name in ("requests", "request") or name == "dashboard" and data["recent_requests"] is not None
            self._json(*plane.envelope(dto, data, server_revision=snapshot.server_revision,
                                       warnings=plane.read_model.warnings(snapshot, partial_history=partial) + notes))

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _dispatch

    return Handler
