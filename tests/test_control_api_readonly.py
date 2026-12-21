"""Phase B first slice: loopback control plane serving bootstrap and runtime read-only."""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

import pytest

from tiancheng_mcp.control_api import contract, runtime_probe, schemas
from tiancheng_mcp.control_api.environment_probe import EnvironmentProbe
from tiancheng_mcp.control_api.read_model import ReadModel
from tiancheng_mcp.control_api.server import ControlPlane

REPO = Path(__file__).resolve().parents[1]
PROFILE = "tiancheng-local"


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc).timestamp()

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def install(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "install"
    (root / "config").mkdir(parents=True)
    (root / "config" / "launcher.defaults.json").write_bytes((REPO / "config" / "launcher.defaults.json").read_bytes())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = tmp_path / "tunnel-client.exe"
    client.write_bytes(b"")
    local = root / "config" / "launcher.local.json"
    local.write_text(json.dumps({"workspace": str(workspace), "tunnelClient": str(client)}), encoding="utf-8")
    return {"root": root, "local": local, "state": root / "state", "workspace": workspace}


def _model(install: dict[str, Path], clock: Clock, platform: str = "windows", process=None) -> ReadModel:
    # No tool is found on PATH, so the environment checks never spawn a process here.
    return ReadModel(install["root"], install["local"], platform=platform, state_dir=install["state"],
                     environ={}, clock=clock, process=process or runtime_probe.process_status,
                     environment=EnvironmentProbe(platform, which=lambda name: None))


@pytest.fixture
def plane(install: dict[str, Path]):
    clock = Clock()
    server = ControlPlane(_model(install, clock), clock=clock)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.test_clock = clock
    yield server
    server.close()
    thread.join(5)


def _call(plane: ControlPlane, method: str, path: str, headers: dict[str, str] | None = None,
          body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", plane.port, timeout=10)
    try:
        sent = {"Host": f"127.0.0.1:{plane.port}", **(headers or {})}
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def _nonce(plane: ControlPlane) -> str:
    status, headers, body = _call(plane, "GET", "/")
    assert status == 200
    match = re.search(rf'<meta name="{contract.NONCE_META_NAME}" content="([^"]+)">', body.decode())
    assert match
    return match.group(1)


def _session(plane: ControlPlane) -> dict[str, str]:
    status, headers, _ = _call(plane, "POST", contract.SESSION_ROUTE,
                               {"Origin": f"http://127.0.0.1:{plane.port}", "X-TianCheng-UI-Nonce": _nonce(plane)})
    assert status == 200
    return {"Cookie": headers["set-cookie"].split(";", 1)[0]}


def _envelope(raw: bytes, dto: str | None = None) -> dict:
    doc = json.loads(raw)
    assert schemas.validate("Envelope", doc) == []
    if dto is not None:
        assert schemas.validate(dto, doc["data"]) == []
    return doc


def _write_state(install: dict[str, Path], **fields) -> None:
    install["state"].mkdir(exist_ok=True)
    state = {"schema_version": 1, "profile": PROFILE, "supervisor_pid": os.getpid(), "tunnel_pid": None,
             "state": "healthy", "generation": 1, "updated_at": datetime.now(timezone.utc).isoformat()}
    state.update(fields)
    (install["state"] / f"tunnel-supervisor-{PROFILE}.json").write_text(json.dumps(state), encoding="utf-8")


def _tree(*roots: Path) -> dict[str, str]:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for root in roots if root.exists() for p in sorted(root.rglob("*")) if p.is_file()}


# ------------------------------------------------------------ handshake

def test_page_carries_the_nonce_and_a_strict_policy(plane: ControlPlane) -> None:
    status, headers, body = _call(plane, "GET", "/")
    assert status == 200 and headers["cache-control"] == "no-store"
    assert "default-src 'none'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    nonce = _nonce(plane)
    assert len(nonce) >= 40 and nonce not in json.dumps(headers)


def test_reads_need_a_session_established_with_the_nonce(plane: ControlPlane) -> None:
    status, _, body = _call(plane, "GET", "/api/v1/bootstrap")
    assert status == 401 and _envelope(body)["errors"][0]["code"] == "SESSION_REQUIRED"
    origin = {"Origin": f"http://127.0.0.1:{plane.port}"}
    status, _, body = _call(plane, "POST", contract.SESSION_ROUTE, {**origin, "X-TianCheng-UI-Nonce": "guess"})
    assert status == 403 and _envelope(body)["errors"][0]["code"] == "NONCE_INVALID"
    status, _, body = _call(plane, "POST", contract.SESSION_ROUTE, {"X-TianCheng-UI-Nonce": _nonce(plane)})
    assert status == 403 and _envelope(body)["errors"][0]["details"] == {"reason": "origin_required"}
    status, headers, body = _call(plane, "POST", contract.SESSION_ROUTE,
                                  {**origin, "X-TianCheng-UI-Nonce": _nonce(plane)})
    assert status == 200
    session = _envelope(body, "UiSession")["data"]
    assert session["established"] and session["handshake_route"] == contract.SESSION_ROUTE
    cookie = headers["set-cookie"]
    assert cookie.startswith(f"{contract.SESSION_COOKIE}_{plane.port}=")
    assert {"HttpOnly", "SameSite=Strict", "Path=/api/v1"} <= {p.strip() for p in cookie.split(";")}
    assert "max-age" not in cookie.lower() and "expires" not in cookie.lower()


def test_bootstrap_and_runtime_are_live_contract_responses(plane: ControlPlane, install) -> None:
    cookie = _session(plane)
    status, _, raw_boot = _call(plane, "GET", "/api/v1/bootstrap", cookie)
    assert status == 200
    boot = _envelope(raw_boot, "Bootstrap")
    status, _, raw_runtime = _call(plane, "GET", "/api/v1/runtime", cookie)
    assert status == 200
    runtime = _envelope(raw_runtime, "Runtime")
    for doc in (boot, runtime):
        assert doc["data_source"] == "live"
        assert {w["code"] for w in doc["warnings"]} == {"RUNTIME_UNKNOWN_ACTIVE", "PLATFORM_NOT_NATIVELY_VERIFIED"}
    data = boot["data"]
    assert boot["server_revision"] == data["server_revision"] == runtime["server_revision"]
    assert data["instance"]["setup_completed"] is True
    assert data["instance"]["workspace"]["path"] == str(install["workspace"])
    assert data["platform_capabilities"] == contract.PLATFORM_BASELINES["windows"]
    assert data["ui"]["sse_supported"] is True and data["ui_session"]["established"] is True
    caps = data["capabilities"]
    assert caps["runtime"]["read"] is True and not any(caps["runtime"]["actions"].values())
    assert caps["diagnostics"] == {"read": True, "actions": {"export": False}, "reason": "read_only_phase"}
    assert caps["environment"] == {"read": True, "actions": {}, "reason": None}
    assert caps["dashboard"] == {"read": True, "actions": {}, "reason": None}
    assert caps["connection"] == {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"}
    assert caps["presets"] == {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"}
    assert caps["settings"] == {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"}
    assert caps["runtime_history"] == {"status": "unavailable", "reason": "persistence_disabled"}
    assert caps["media"]["images"] == {"status": "planned", "reason": "not_implemented"}
    for key in ("service", "tunnel", "mcp_roundtrip", "active_config", "generation"):
        assert data["runtime"][key] == runtime["data"][key]
    assert runtime["data"]["service"]["state"] == "stopped"
    assert runtime["data"]["active_config"] == {**runtime["data"]["active_config"], "state": "runtime_unknown",
                                                "reason_code": "service_not_running"}


def test_diagnostics_requires_session_and_reports_only_observations(plane: ControlPlane, install):
    path = "/api/v1/diagnostics/summary"
    assert _call(plane, "GET", path)[0] == 401
    status, _, raw = _call(plane, "GET", path, _session(plane))
    assert status == 200
    doc = _envelope(raw, "DiagnosticSummary")
    assert doc["data_source"] == "live"
    data = doc["data"]
    assert data["overall"] == "warning"
    checks = {check["check_id"]: check for check in data["checks"]}
    assert checks["service"]["state"] == "warning"
    assert checks["storage"]["state"] == checks["agent_provider"]["state"] == "not_checked"
    assert data["versions"]["tunnel_client"] is None
    assert str(install["workspace"]) not in str(data)


def test_environment_is_a_live_contract_response(plane: ControlPlane, install) -> None:
    assert _call(plane, "GET", "/api/v1/environment")[0] == 401
    cookie = _session(plane)
    status, _, raw = _call(plane, "GET", "/api/v1/environment", cookie)
    assert status == 200
    doc = _envelope(raw, "Environment")
    boot = _envelope(_call(plane, "GET", "/api/v1/bootstrap", cookie)[2])
    assert doc["data_source"] == "live" and doc["server_revision"] == boot["server_revision"]
    data = doc["data"]
    assert data["platform"] == "windows" and data["platform_capabilities"] == contract.PLATFORM_BASELINES["windows"]
    assert data["workspace_candidates"] == [] and data["tunnel_client_candidates"] == []
    checks = {c["check_id"]: c for c in data["checks"]}
    assert checks["tunnel_client"]["state"] == "ready" and checks["uv"]["reason_code"] == "not_found"
    assert json.dumps(str(install["local"].parent))[1:-1] not in raw.decode()



def test_dashboard_is_a_live_contract_response(plane: ControlPlane, install) -> None:
    assert _call(plane, "GET", "/api/v1/dashboard")[0] == 401
    cookie = _session(plane)
    status, _, raw = _call(plane, "GET", "/api/v1/dashboard", cookie)
    assert status == 200
    doc = _envelope(raw, "Dashboard")
    boot = _envelope(_call(plane, "GET", "/api/v1/bootstrap", cookie)[2])
    assert doc["data_source"] == "live" and doc["server_revision"] == boot["server_revision"]
    # The dashboard adds only warnings about the request sources behind its recent requests.
    assert doc["warnings"][:len(boot["warnings"])] == boot["warnings"]
    assert {w["code"] for w in doc["warnings"][len(boot["warnings"]):]} <= {
        "REQUEST_HISTORY_PARTIAL", "PERSISTENCE_DISABLED", "REQUEST_HISTORY_UNAVAILABLE", "REQUEST_INDEX_BEHIND",
        "REQUEST_RECORDS_INCOMPLETE", "REQUEST_RECORDS_OFF", "REQUEST_RECORDS_UNREADABLE"}
    data = doc["data"]
    for key in ("service", "tunnel", "mcp_roundtrip", "active_config", "generation"):
        assert data["runtime"][key] == boot["data"]["runtime"][key]
    assert data["workspace"] == boot["data"]["instance"]["workspace"]
    assert data["presets"] == {"active_preset_id": None, "next_start_preset_id": None,
                               "value_state": "runtime_unknown", "reason_code": "profile_not_inspectable"}
    assert (data["pending_restart_count"], data["pending_restart_reason"]) == (None, "active_snapshot_unavailable")
    # Persistence is off in this install: history is a configuration fact, not an empty list.
    # History is off but execution records are on by default (nothing recorded yet): an empty list, not null.
    assert (data["recent_requests"], data["recent_requests_reason"]) == ([], None)
    stats = data["stats"]
    assert (stats["requests"], stats["requests_reason"], stats["failed"]) == (0, None, 0)
    assert (stats["pending_approvals"], stats["pending_approvals_reason"]) == (None, "approvals_not_observable")
    assert data["storage"]["state"] == "disabled" and data["storage"]["enabled"] is False
    assert [(a["code"], a["severity"]) for a in data["attention"]] == [("profile_not_inspectable", "info")]
    assert stats["attention"] == 1 and data["last_receipt"] is None
    assert json.dumps(str(install["local"].parent))[1:-1] not in raw.decode()
    # Without history the execution records still list tool calls; the page says history is off.
    assert boot["data"]["capabilities"]["requests"] == {"read": True, "actions": {"cancel": False},
                                                         "reason": "read_only_phase"}
    status, _, raw = _call(plane, "GET", "/api/v1/requests", cookie)
    doc = _envelope(raw, "RequestPage")
    assert status == 200 and doc["data"]["items"] == []
    assert "PERSISTENCE_DISABLED" in {w["code"] for w in doc["warnings"]}


# ------------------------------------------------------------- boundary

@pytest.mark.parametrize(("headers", "reason"), [
    ({"Host": "evil.example:80"}, "host_not_allowed"),
    ({"Origin": "http://evil.example"}, "origin_not_allowed"),
    ({"Origin": "http://127.0.0.1:1"}, "origin_not_allowed"),
    ({"Sec-Fetch-Site": "same-site"}, "cross_site_request"),
    ({"Sec-Fetch-Site": "cross-site"}, "cross_site_request"),
])
@pytest.mark.parametrize("path", ["/", "/api/v1/runtime"])
def test_foreign_hosts_origins_and_sites_are_rejected(plane: ControlPlane, headers, reason, path) -> None:
    status, response_headers, body = _call(plane, "GET", path, {**_session(plane), **headers})
    assert status == 403
    doc = _envelope(body)
    assert doc["errors"][0]["code"] == "ORIGIN_REJECTED" and doc["errors"][0]["details"] == {"reason": reason}
    assert plane._nonce not in body.decode()


def test_no_cors_no_writes_and_no_nonce_outside_the_page(plane: ControlPlane) -> None:
    cookie = _session(plane)
    seen = []
    for method, path in [("OPTIONS", "/api/v1/runtime"), ("POST", "/api/v1/bootstrap"), ("PUT", "/api/v1/runtime"),
                         ("DELETE", "/api/v1/runtime"), ("POST", "/api/v1/settings/prepare"),
                         ("POST", "/api/v1/runtime/start"), ("GET", "/api/v1/runtime?x=1"),
                         ("GET", "/api/v1/bootstrap"), ("GET", "/app.mjs")]:
        status, headers, body = _call(plane, method, path, {**cookie, "Origin": f"http://127.0.0.1:{plane.port}"})
        seen.append((status, headers, body))
        assert not any(name.startswith("access-control-") for name in headers)
        if path.startswith("/api/v1") and status != 200:
            assert status == 404 and _envelope(body)["errors"][0]["code"] == "UNKNOWN_ROUTE"
    for status, headers, body in seen:
        assert plane._nonce not in body.decode() and plane._nonce not in json.dumps(headers)


def test_sessions_expire_when_idle(plane: ControlPlane) -> None:
    cookie = _session(plane)
    plane.test_clock.now += contract.SESSION_IDLE_SECONDS - 5
    assert _call(plane, "GET", "/api/v1/runtime", cookie)[0] == 200
    plane.test_clock.now += contract.SESSION_IDLE_SECONDS + 1
    status, _, body = _call(plane, "GET", "/api/v1/runtime", cookie)
    assert status == 401 and _envelope(body)["errors"][0]["code"] == "SESSION_EXPIRED"
    assert _call(plane, "GET", "/api/v1/runtime", cookie)[0] == 401


def test_repeated_bad_nonces_are_rate_limited(plane: ControlPlane) -> None:
    origin = {"Origin": f"http://127.0.0.1:{plane.port}", "X-TianCheng-UI-Nonce": "guess"}
    codes = [_call(plane, "POST", contract.SESSION_ROUTE, origin)[0] for _ in range(12)]
    assert codes[:10] == [403] * 10 and codes[10:] == [429, 429]
    status, _, body = _call(plane, "POST", contract.SESSION_ROUTE, {**origin, "X-TianCheng-UI-Nonce": _nonce(plane)})
    error = _envelope(body)["errors"][0]
    assert status == 429 and error["code"] == "RATE_LIMITED" and error["retry_after_ms"] > 0


def test_reads_change_nothing_on_disk(plane: ControlPlane, install) -> None:
    before = _tree(install["root"], install["workspace"])
    cookie = _session(plane)
    for _ in range(3):
        for path in ("/api/v1/bootstrap", "/api/v1/runtime", "/api/v1/environment", "/api/v1/dashboard",
                     "/api/v1/diagnostics/summary"):
            assert _call(plane, "GET", path, cookie)[0] == 200
    assert _tree(install["root"], install["workspace"]) == before
    assert not install["state"].exists()


def test_broken_config_is_a_contract_error_without_details(plane: ControlPlane, install) -> None:
    cookie = _session(plane)
    install["local"].write_text("{not json", encoding="utf-8")
    status, _, body = _call(plane, "GET", "/api/v1/bootstrap", cookie)
    doc = _envelope(body)
    assert status == 422 and doc["errors"][0]["code"] == "CONFIG_VALIDATION_FAILED"
    assert doc["errors"][0]["details"] == {"reason": "launcher_config_unreadable"}
    assert "JSONDecodeError" not in body.decode() and "Expecting" not in body.decode()


# ------------------------------------------------------------- revisions

def test_config_revision_follows_the_files(install) -> None:
    clock = Clock()
    model = _model(install, clock)
    first = model.snapshot()
    assert model.snapshot().config_revision == first.config_revision
    install["local"].write_text(install["local"].read_text(encoding="utf-8") + " ", encoding="utf-8")
    second = model.snapshot()
    assert second.config_revision != first.config_revision
    assert second.server_revision != first.server_revision
    policy = install["root"] / "config" / "access-policy.json"
    policy.mkdir()  # present but unreadable as a file
    unreadable = model.snapshot()
    assert unreadable.config_revision is None
    assert schemas.validate("Bootstrap", model.bootstrap(unreadable, _ui_session())) == []
    overridden = ReadModel(install["root"], install["local"], platform="windows", state_dir=install["state"],
                           environ={"TIANCHENG_WORKSPACE": str(install["workspace"])}, clock=clock)
    policy.rmdir()
    assert overridden.snapshot().config_revision != model.snapshot().config_revision


def _ui_session() -> dict:
    return {"mode": "same_origin_cookie", "established": True, "expires_at": "2026-10-26T00:00:00.000Z",
            "write_headers": list(contract.WRITE_HEADERS), "nonce_delivery": "html_meta",
            "handshake_route": contract.SESSION_ROUTE, "idle_timeout_ms": 1_800_000}


# --------------------------------------------------------- runtime probe

def _runtime(install, clock: Clock, platform: str = "windows", process=None) -> dict:
    model = _model(install, clock, platform, process)
    snapshot = model.snapshot()
    data = model.runtime(snapshot)
    assert schemas.validate("Runtime", data) == []
    assert schemas.validate("Bootstrap", model.bootstrap(snapshot, _ui_session())) == []
    return data


def test_healthy_live_supervisor_reads_as_running(install) -> None:
    _write_state(install)
    runtime = _runtime(install, Clock())
    assert runtime["service"]["state"] == "running"
    assert contract.ID_PATTERNS["generation"].fullmatch(runtime["generation"])
    assert runtime["tunnel"]["state"] == "verified"
    assert runtime["mcp_roundtrip"] == {**runtime["mcp_roundtrip"], "state": "unverified",
                                        "reason_code": "roundtrip_probe_unavailable"}
    assert runtime["active_config"]["reason_code"] == "active_snapshot_unavailable"
    assert runtime["started_at"] is not None and runtime["last_known"] is None
    model = _model(install, Clock())
    message = next(w["message"] for w in model.warnings(model.snapshot()) if w["code"] == "RUNTIME_UNKNOWN_ACTIVE")
    assert "服务未运行" not in message
    _write_state(install, generation=2)
    assert _runtime(install, Clock())["generation"] != runtime["generation"]


def test_runtime_state_directory_does_not_move_the_supervisor_probe(install) -> None:
    # runtimeStateDirectory is the MCP runtime store; tc pins the supervisor
    # to <project>/state, so the default probe location must not follow it.
    configured = install["root"].parent / "external-runtime"
    configured.mkdir()
    local_doc = json.loads(install["local"].read_text(encoding="utf-8"))
    local_doc.update({"defaultProfile": PROFILE, "runtimeStateDirectory": str(configured)})
    install["local"].write_text(json.dumps(local_doc), encoding="utf-8")
    model = ReadModel(install["root"], install["local"], platform="windows", environ={}, clock=Clock())
    assert model.state_dir == install["state"].resolve()

    _write_state(install)
    runtime = model.runtime(model.snapshot())
    assert runtime["service"]["state"] == "running" and runtime["tunnel"]["state"] == "verified"
    assert runtime["generation"] is not None

    (install["state"] / f"tunnel-supervisor-{PROFILE}.json").replace(configured / f"tunnel-supervisor-{PROFILE}.json")
    runtime = model.runtime(model.snapshot())
    assert runtime["service"]["state"] == "stopped" and runtime["generation"] is None


def test_degraded_supervisor_keeps_service_but_fails_tunnel(install) -> None:
    _write_state(install, state="degraded")
    runtime = _runtime(install, Clock())
    assert runtime["service"]["state"] == "running"
    assert runtime["tunnel"] == {**runtime["tunnel"], "state": "failed", "reason_code": "tunnel_not_ready"}


def test_state_left_by_a_dead_supervisor_is_unknown_not_running(install) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    _write_state(install, supervisor_pid=child.pid)
    runtime = _runtime(install, Clock())
    assert runtime["service"] == {**runtime["service"], "state": "unknown",
                                  "reason_code": "supervisor_exited_unexpectedly"}
    assert runtime["generation"] is None and runtime["last_known"]["service_state"] == "running"


def test_reused_pid_newer_than_the_state_file_is_stale(install) -> None:
    written = datetime.now(timezone.utc) - timedelta(hours=1)
    _write_state(install, updated_at=written.isoformat())
    started = written.timestamp() + 600
    runtime = _runtime(install, Clock(), process=lambda pid: ("alive", started))
    assert runtime["service"]["reason_code"] == "supervisor_state_stale"


@pytest.mark.parametrize(("fields", "state", "reason"), [
    ({"state": "stopped"}, "stopped", None),
    ({"state": "failed", "error": "restart_budget_exhausted"}, "failed", "restart_budget_exhausted"),
    ({"state": "failed", "error": "something else"}, "failed", "supervisor_failed"),
    ({"state": "recovering"}, "starting", "supervisor_recovering"),
    ({"state": "stopping"}, "stopping", None),
    ({"state": "brand_new"}, "unknown", "unrecognized_supervisor_state"),
])
def test_supervisor_states_map_to_service_facts(install, fields, state, reason) -> None:
    _write_state(install, **fields)
    runtime = _runtime(install, Clock())
    assert (runtime["service"]["state"], runtime["service"]["reason_code"]) == (state, reason)
    assert runtime["generation"] is None
    assert runtime["active_config"]["state"] == "runtime_unknown"


def test_terminal_states_hold_even_when_the_supervisor_is_gone(install) -> None:
    _write_state(install, state="stopped", supervisor_pid=2**22 + 7)
    assert _runtime(install, Clock(), process=lambda pid: ("dead", None))["service"]["state"] == "stopped"
    _write_state(install, state="healthy")
    runtime = _runtime(install, Clock(), process=lambda pid: ("unknown", None))
    assert runtime["service"]["reason_code"] == "process_check_unavailable"


@pytest.mark.parametrize("content", ["{not json", json.dumps({"schema_version": 2}), json.dumps(
    {"schema_version": 1, "profile": "other", "supervisor_pid": 1, "state": "healthy", "generation": 1,
     "updated_at": "2026-10-26T00:00:00+00:00"})])
def test_unusable_state_files_read_as_unknown(install, content) -> None:
    install["state"].mkdir()
    (install["state"] / f"tunnel-supervisor-{PROFILE}.json").write_text(content, encoding="utf-8")
    assert _runtime(install, Clock())["service"]["reason_code"] == "supervisor_state_unreadable"


def test_platform_and_supervisor_settings_without_a_state_file(install) -> None:
    assert _runtime(install, Clock())["service"]["state"] == "stopped"
    linux = _runtime(install, Clock(), platform="linux")
    assert linux["service"]["reason_code"] == "runtime_observer_unavailable"
    install["local"].write_text(json.dumps({"supervisor": {"enabled": False}}), encoding="utf-8")
    assert _runtime(install, Clock())["service"]["reason_code"] == "supervisor_disabled"


def test_process_status_sees_this_process() -> None:
    status, started = runtime_probe.process_status(os.getpid())
    assert status == "alive" and started <= datetime.now(timezone.utc).timestamp()


# ---------------------------------------------------------------- imports

def test_control_plane_never_imports_a_service_owner() -> None:
    package = Path(contract.__file__).parent
    owners = {"service", "server", "durable_runtime", "jobs", "agents", "runtime_state", "execution_store",
              "tunnel_supervisor", "grants"}
    for source in package.glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                names = {alias.name for alias in node.names}
                # The settings catalogue reads profile definitions with the strict loader; no registry.
                if node.module == "agents" and names == {"load_agent_profile_definitions"}:
                    continue
                assert node.module not in owners, f"{source.name} imports ..{node.module}"
