"""HTTP bridge: secret path, client IP grants, Bearer token, admin page, and real MCP calls."""
from __future__ import annotations

import json
from pathlib import Path
import re

import pytest
from starlette.testclient import TestClient

from tiancheng_mcp.remote.bridge_admin import build_admin_app
from tiancheng_mcp.remote.bridge_state import BridgeState, parse_client_ip, parse_network
from tiancheng_mcp.remote.http_host import BridgeSettings, build_bridge_app
from tiancheng_mcp.server import create_server

PUBLIC = "bridge.example.com"
ACCEPT = "application/json, text/event-stream"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def state(tmp_path: Path, clock: Clock) -> BridgeState:
    return BridgeState(tmp_path / "bridge-state", clock=clock)


@pytest.fixture
def client(service, state: BridgeState, tmp_path: Path):
    settings = BridgeSettings(state_directory=tmp_path / "bridge-state", public_hosts=(PUBLIC,))
    app = build_bridge_app(create_server(service), state, settings)
    with TestClient(app, base_url=f"https://{PUBLIC}") as test_client:
        yield test_client


def _post(client, state, body, *, ip="203.0.113.7", token=None, path=None):
    headers = {"content-type": "application/json", "accept": ACCEPT}
    if ip is not None:
        headers["x-real-ip"] = ip
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return client.post(path or f"/{state.secret_path}/mcp", headers=headers, content=json.dumps(body))


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


# -- state ------------------------------------------------------------------

def test_parse_client_ip_normalizes_and_rejects_garbage():
    assert parse_client_ip(" 203.0.113.7 ") == "203.0.113.7"
    assert parse_client_ip("::ffff:203.0.113.7") == "203.0.113.7"
    assert parse_client_ip("2001:DB8::1") == "2001:db8::1"
    assert parse_client_ip("203.0.113.7, 10.0.0.1") is None
    assert parse_client_ip(None) is None


def test_parse_network_refuses_overly_broad_ranges():
    assert parse_network("203.0.113.7") == "203.0.113.7/32"
    assert parse_network("2001:db8::1/64") == "2001:db8::/64"
    for broad in ("0.0.0.0/0", "10.0.0.0/8", "::/0", "2001:db8::/32"):
        with pytest.raises(ValueError):
            parse_network(broad)


def test_state_persists_hashed_token_and_grants(tmp_path: Path, clock: Clock):
    first = BridgeState(tmp_path / "s", clock=clock)
    token = first.issue_token(3600)
    first.grant("203.0.113.7", None, "gpt")
    raw = (tmp_path / "s" / "bridge.json").read_text(encoding="utf-8")
    assert token not in raw
    second = BridgeState(tmp_path / "s", clock=clock)
    assert second.secret_path == first.secret_path
    assert second.check_token(f"Bearer {token}") == "ok"
    assert second.ip_allowed("203.0.113.7")


def test_token_and_grant_expiry(state: BridgeState, clock: Clock):
    token = state.issue_token(60)
    state.grant("203.0.113.7", 30)
    assert state.check_token(f"bearer {token}") == "ok"
    clock.now += 31
    assert not state.ip_allowed("203.0.113.7")
    clock.now += 30
    assert state.check_token(f"Bearer {token}") == "expired"
    assert state.check_token("Bearer nope") == "invalid"
    assert state.check_token(None) == "missing"
    state.revoke_token()
    assert state.check_token(f"Bearer {token}") == "unset"


def test_new_token_invalidates_old(state: BridgeState):
    old = state.issue_token(60)
    new = state.issue_token(60)
    assert state.check_token(f"Bearer {old}") == "invalid"
    assert state.check_token(f"Bearer {new}") == "ok"


def test_pending_is_bounded_and_cleared_by_grant(state: BridgeState):
    for i in range(40):
        state.note_denied(f"198.51.100.{i}", "missing")
    pending = state.snapshot()["pending"]
    assert len(pending) == 32
    state.grant("198.51.100.0/24", 60)
    assert state.snapshot()["pending"] == []


# -- gate ---------------------------------------------------------------------

def test_wrong_path_is_404_and_not_recorded(client, state):
    response = _post(client, state, LIST, path="/mcp")
    assert response.status_code == 404
    assert state.snapshot()["pending"] == []


def test_missing_client_ip_header_is_refused(client, state):
    state.grant("203.0.113.7", 60)
    token = state.issue_token(60)
    assert _post(client, state, LIST, ip=None, token=token).status_code == 403


def test_unapproved_ip_is_403_and_queued_with_token_verdict(client, state):
    token = state.issue_token(60)
    response = _post(client, state, LIST, token=token)
    assert response.status_code == 403
    assert response.json() == {
        "error": "ip_not_authorized", "ip": "203.0.113.7",
        "hint": "Ask the owner to approve this IP on the local bridge admin page, then retry.",
    }
    [entry] = state.snapshot()["pending"]
    assert (entry["ip"], entry["token"], entry["count"]) == ("203.0.113.7", "ok", 1)


def test_approved_ip_still_needs_token(client, state):
    state.grant("203.0.113.7", 60)
    assert _post(client, state, LIST).status_code == 401
    state.issue_token(60)
    response = _post(client, state, LIST, token="tcb_wrong")
    assert response.status_code == 401
    assert response.json() == {"error": "token_invalid"}


def test_unknown_host_header_is_rejected(service, state, tmp_path):
    settings = BridgeSettings(state_directory=tmp_path / "bridge-state", public_hosts=(PUBLIC,))
    app = build_bridge_app(create_server(service), state, settings)
    state.grant("203.0.113.7", 60)
    token = state.issue_token(60)
    with TestClient(app, base_url="https://evil.example.net") as other:
        assert _post(other, state, LIST, token=token).status_code in (400, 421)


def test_authorized_call_lists_and_runs_tools(client, state, workspace: Path):
    state.grant("203.0.113.0/24", 60)
    token = state.issue_token(60)
    listed = _post(client, state, LIST, token=token)
    assert listed.status_code == 200, listed.text
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert {"write_text", "list_dir"} <= names
    (workspace / "hello.txt").write_text("hi", encoding="utf-8")
    called = _post(client, state, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "list_dir", "arguments": {"path": "."}},
    }, ip="203.0.113.99", token=token)
    assert called.status_code == 200, called.text
    assert "hello.txt" in json.dumps(called.json()["result"])


# -- admin page ---------------------------------------------------------------

@pytest.fixture
def admin(state: BridgeState):
    app = build_admin_app(state, admin_port=18766, public_host=PUBLIC)
    with TestClient(app, base_url="http://127.0.0.1:18766") as test_client:
        yield test_client


def _csrf(admin) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', admin.get("/").text).group(1)


def test_admin_rejects_foreign_host_origin_and_missing_csrf(state):
    app = build_admin_app(state, admin_port=18766, public_host=PUBLIC)
    with TestClient(app, base_url="http://attacker.example:18766") as foreign:
        assert foreign.get("/").status_code == 421
    with TestClient(app, base_url="http://127.0.0.1:18766") as local:
        csrf = _csrf(local)
        assert local.post("/token", data={"csrf": "x", "ttl": "1d"}).status_code == 403
        assert local.post("/token", data={"csrf": csrf, "ttl": "1d"},
                          headers={"origin": "http://attacker.example"}).status_code == 403
    assert state.token_status() == {"configured": False}


def test_admin_approves_pending_and_issues_token_once(admin, state):
    state.note_denied("203.0.113.7", "missing")
    page = admin.get("/").text
    assert "203.0.113.7" in page and f"https://{PUBLIC}/{state.secret_path}/mcp" in page
    csrf = _csrf(admin)
    response = admin.post("/grant", data={"csrf": csrf, "network": "203.0.113.7", "ttl": "1h"})
    assert response.status_code == 200
    assert state.ip_allowed("203.0.113.7")
    issued = admin.post("/token", data={"csrf": csrf, "ttl": "7d"}).text
    token = re.search(r"tcb_[A-Za-z0-9_-]+", issued).group(0)
    assert state.check_token(f"Bearer {token}") == "ok"
    assert "Authorization: Bearer " + token in issued
    assert token not in admin.get("/").text


def test_admin_rejects_bad_input_without_changing_state(admin, state):
    csrf = _csrf(admin)
    response = admin.post("/grant", data={"csrf": csrf, "network": "0.0.0.0/0", "ttl": "1h"})
    assert response.status_code == 400
    assert state.snapshot()["grants"] == []
    assert admin.post("/token", data={"csrf": csrf, "ttl": "999d"}).status_code == 400


def test_admin_rotates_path(admin, state):
    before = state.secret_path
    admin.post("/path/rotate", data={"csrf": _csrf(admin)})
    assert state.secret_path != before


def test_bridge_settings_validate():
    with pytest.raises(ValueError):
        BridgeSettings(state_directory=Path("x"), port=18765, admin_port=18765)
    with pytest.raises(ValueError):
        BridgeSettings(state_directory=Path("x"), public_hosts=("https://a.example",))


def test_admin_accepts_browser_form_post_with_null_origin_only_when_same_origin(admin, state):
    csrf = _csrf(admin)
    blocked = admin.post("/token", data={"csrf": csrf, "ttl": "1d"},
                         headers={"origin": "null", "sec-fetch-site": "cross-site"})
    assert blocked.status_code == 403
    allowed = admin.post("/token", data={"csrf": csrf, "ttl": "1d"},
                         headers={"origin": "null", "sec-fetch-site": "same-origin"})
    assert allowed.status_code == 200
    assert state.token_status()["configured"]
