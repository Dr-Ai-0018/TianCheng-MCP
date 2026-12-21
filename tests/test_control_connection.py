"""C2-5 connection facts: configured paths never inherit runtime verification."""
from dataclasses import replace
import json
import os

import pytest

from tiancheng_mcp.control_api import connection_probe, connection_secrets, contract, schemas
from tiancheng_mcp.control_api.environment_probe import EnvironmentProbe
from tiancheng_mcp.control_api.runtime_probe import RuntimeObservation
from test_control_api_readonly import _call, _envelope, _session, _tree, _write_state, install, plane  # noqa: F401

AT = "2026-11-06T00:00:00.000Z"
SERVICE_STATES = ("running", "starting", "stopping", "stopped", "failed", "unknown")


@pytest.fixture(autouse=True)
def isolate_user_key(monkeypatch):
    monkeypatch.setattr(connection_secrets, '_user_configured', lambda: False)


def observation(service="running", reason=None):
    fact = lambda state, reason=None: {"state": state, "reason_code": reason, "observed_at": AT}
    return RuntimeObservation(fact(service, reason), fact("verified"),
                              fact("unverified", "roundtrip_probe_unavailable"),
                              fact("runtime_unknown", "active_snapshot_unavailable"), "gen", AT, None)


def topology(config, runtime=None, platform="windows"):
    data = connection_probe.connection(config, runtime or observation(), platform=platform, at=AT,
                                        probe=EnvironmentProbe(platform))
    assert schemas.validate("Connection", data) == []
    return data, {n["node_id"]: n for n in data["nodes"]}


@pytest.mark.parametrize(("state", "reason", "expected", "code"), [
    ("running", None, "unverified", "local_service_not_probed"),
    ("starting", None, "unverified", "service_starting"),
    ("starting", "supervisor_recovering", "unverified", "supervisor_recovering"),
    ("stopping", None, "unverified", "service_stopping"),
    ("stopped", None, "unverified", "service_not_running"),
    ("failed", "supervisor_failed", "failed", "supervisor_failed"),
    ("unknown", "process_check_unavailable", "unknown", "process_check_unavailable"),
])
def test_service_does_not_claim_an_mcp_probe(state, reason, expected, code):
    _, nodes = topology({}, observation(state, reason))
    node = nodes["local_service"]
    assert (node["state"], node["reason_code"]) == (expected, code)
    assert node["version"] is node["source"] is node["failure"] is None
    assert node["checked_at"] == AT


@pytest.mark.parametrize("service", SERVICE_STATES)
@pytest.mark.parametrize("exists", [False, True])
def test_client_path_is_never_verified(tmp_path, service, exists):
    path = tmp_path / 'client.exe'
    if exists:
        path.write_bytes(b'')
    _, nodes = topology({"tunnelClient": str(path)}, observation(service))
    node = nodes["tunnel_client"]
    expected = (("unverified", "client_path_only") if exists else
                ("failed", "not_found") if service in ("stopped", "failed") else
                ("unverified", "next_start_client_unavailable"))
    assert (node["state"], node["reason_code"]) == expected
    assert node["path"]["path"] == str(path) and node["path"]["sensitivity"] == "local_identity"
    assert node["source"] == "local_config" and node["version"] is None
    assert '下次启动配置' in node["label"]


@pytest.mark.parametrize("service", SERVICE_STATES)
def test_unconfigured_client_is_a_next_start_failure_only_when_down(service):
    _, nodes = topology({}, observation(service))
    node = nodes["tunnel_client"]
    assert node["reason_code"] == ("not_configured" if service in ("stopped", "failed")
                                    else "next_start_client_unavailable")


@pytest.mark.parametrize("service", SERVICE_STATES)
def test_linux_config_not_connected_stays_unknown(service):
    _, nodes = topology({}, observation(service), "linux")
    assert (nodes["tunnel_client"]["state"], nodes["tunnel_client"]["reason_code"]) == (
        "unknown", "runtime_observer_unavailable")


@pytest.mark.parametrize("service", SERVICE_STATES)
def test_linux_not_executable_is_a_configuration_fact(tmp_path, monkeypatch, service):
    client = tmp_path / 'client'
    client.write_bytes(b'')
    monkeypatch.setattr(os, 'access', lambda *args: False)
    _, nodes = topology({"tunnelClient": str(client)}, observation(service), "linux")
    assert nodes["tunnel_client"]["reason_code"] == (
        "not_executable" if service in ("stopped", "failed") else "next_start_client_unavailable")


@pytest.mark.parametrize("agent", [None, '', 'profiles.json'])
def test_agent_node_and_edge_are_omitted_together(agent):
    data, nodes = topology({"agentProfilesPath": agent})
    edges = [e for e in data["edges"] if e["to_node"] == "agent_runtime"]
    assert bool(edges) == ("agent_runtime" in nodes) == bool(agent)
    if agent:
        assert nodes["agent_runtime"]["reason_code"] == "agent_not_checked"
        assert nodes["agent_runtime"]["next_action"] == "run_agent_preflight"


@pytest.mark.parametrize(("state", "reason"), [("verified", None), ("failed", "tunnel_not_ready"),
                                                ("unknown", "service_not_running")])
def test_tunnel_and_stdio_edges_keep_their_own_facts(state, reason):
    runtime = replace(observation(), tunnel={"state": state, "reason_code": reason, "observed_at": AT})
    data, nodes = topology({}, runtime)
    assert nodes["tunnel"]["state"] == state and nodes["tunnel"]["reason_code"] == reason
    assert data["edges"][0]["state"] == state and '当前运行' in data["edges"][0]["label"]
    assert data["edges"][1]["state"] == nodes["mcp_roundtrip"]["state"] == "unverified"


def test_changing_configured_binary_does_not_reassign_runtime_evidence(tmp_path):
    runtime = observation()
    paths = [tmp_path / 'A.exe', tmp_path / 'B.exe', tmp_path / 'C.exe']
    paths[0].write_bytes(b'')
    paths[1].write_bytes(b'')
    outputs = [topology({"tunnelClient": str(p)}, runtime) for p in paths]
    assert [nodes["tunnel_client"]["reason_code"] for _, nodes in outputs] == [
        'client_path_only', 'client_path_only', 'next_start_client_unavailable']
    assert all(nodes["tunnel_client"]["state"] == 'unverified' for _, nodes in outputs)
    assert all(nodes["tunnel"] == outputs[0][1]["tunnel"] for _, nodes in outputs)
    assert all(data["edges"] == outputs[0][0]["edges"] for data, _ in outputs)


def test_authenticated_endpoint_is_read_only_and_shares_revision(plane, install, monkeypatch):
    cookie = _session(plane)
    monkeypatch.setattr('subprocess.Popen', lambda *a, **kw: pytest.fail('connection spawned a process'))
    before = _tree(install['root'], install['workspace'])
    status, _, raw = _call(plane, 'GET', '/api/v1/connection', cookie)
    doc = _envelope(raw, 'Connection')
    assert status == 200 and doc['data']['tunnel_id'] is None
    warning = next(w for w in doc['warnings'] if w['code'] == 'TUNNEL_ID_NOT_READ')
    assert warning['field'] == 'tunnel_id' and 'tc' in warning['message']
    status, _, boot_raw = _call(plane, 'GET', '/api/v1/bootstrap', cookie)
    boot = _envelope(boot_raw, 'Bootstrap')
    assert status == 200 and doc['server_revision'] == boot['server_revision']
    assert boot['data']['capabilities']['connection'] == {
        'catalog': True, 'prepare': False, 'commit': False, 'reason': 'read_only_phase'}
    assert not boot['data']['capabilities']['secrets']['read']
    assert before == _tree(install['root'], install['workspace'])


def test_endpoint_requires_session_and_has_no_write_routes(plane):
    assert _call(plane, 'GET', '/api/v1/connection')[0] == 401
    cookie = _session(plane)
    for method, path in [('POST', '/api/v1/connection'), *[
            ('POST', '/api/v1/connection/' + name) for name in ('validate', 'prepare', 'commit', 'client-detect')]]:
        status, _, raw = _call(plane, method, path, cookie)
        assert status == 404 and _envelope(raw)['errors'][0]['code'] == 'UNKNOWN_ROUTE'


def test_linux_tunnel_warning_is_platform_specific(plane):
    plane.read_model.platform = 'linux'
    status, _, raw = _call(plane, 'GET', '/api/v1/connection', _session(plane))
    assert status == 200
    warning = next(w for w in _envelope(raw)['warnings'] if w['code'] == 'TUNNEL_ID_NOT_READ')
    assert 'Linux' in warning['message'] and 'tc' not in warning['message']
