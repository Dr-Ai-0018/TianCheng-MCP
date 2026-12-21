"""Connection topology from runtime observations and next-start configuration.

Only the configured client's path is inspected. No executable, port probe,
profile parser or Agent preflight runs here. A live supervisor does not prove
that the MCP service or the configured client has been verified.
"""
from __future__ import annotations

from typing import Any

from .environment_probe import EnvironmentProbe
from .runtime_probe import RuntimeObservation


def connection(config: dict[str, Any], runtime: RuntimeObservation, *, platform: str,
               at: str, probe: EnvironmentProbe) -> dict[str, Any]:
    def node(node_id: str, label: str, state: str, reason: str | None, *, checked_at: str = at,
             path: dict | None = None, source: str | None = None, action: str | None = None) -> dict:
        return {"node_id": node_id, "label": label, "state": state, "reason_code": reason,
                "checked_at": checked_at, "version": None, "path": path, "source": source,
                "failure": None, "next_action": action}

    service = runtime.service
    state, reason = service["state"], service["reason_code"]
    if state == "running":
        state, reason = "unverified", "local_service_not_probed"
    elif state in ("starting", "stopping"):
        reason = reason or "service_" + state
        state = "unverified"
    elif state == "stopped":
        state, reason = "unverified", "service_not_running"
    nodes = [node("local_service", "本机服务", state, reason, checked_at=service["observed_at"])]

    # Reuse only the path check, never checks(), which would launch version probes.
    check = probe._tunnel_client(config, lambda *args, **kw: {
        "state": args[3], "path": kw.get("path"), "reason": kw.get("reason")})
    if platform == "linux" and check["reason"] == "not_configured":
        state, reason = "unknown", "runtime_observer_unavailable"
    elif check["state"] == "ready":
        state, reason = "unverified", "client_path_only"
    elif service["state"] in ("stopped", "failed"):
        state, reason = "failed", check["reason"]
    else:
        state, reason = "unverified", "next_start_client_unavailable"
    nodes.append(node("tunnel_client", "tunnel-client（下次启动配置）", state, reason,
                      path=check["path"], source="local_config"))
    for node_id, label in (("tunnel", "Tunnel"), ("mcp_roundtrip", "工具往返")):
        fact = getattr(runtime, node_id)
        nodes.append(node(node_id, label, fact["state"], fact["reason_code"], checked_at=fact["observed_at"]))
    edges = [
        {"from_node": "tunnel", "to_node": "tunnel_client", "state": runtime.tunnel["state"],
         "label": "MCP 请求（当前运行）"},
        {"from_node": "tunnel_client", "to_node": "local_service", "state": runtime.mcp_roundtrip["state"],
         "label": "stdio"},
    ]
    if config.get("agentProfilesPath"):
        nodes.append(node("agent_runtime", "本地 Agent", "unverified", "agent_not_checked",
                          action="run_agent_preflight"))
        edges.append({"from_node": "local_service", "to_node": "agent_runtime", "state": "unverified",
                      "label": "Agent 调用（未检查）"})
    return {"tunnel_id": None, "nodes": nodes, "edges": edges, "secrets": [], "observed_at": at}
