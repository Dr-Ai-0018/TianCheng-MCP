"""Read-only diagnostics from the same observations as the dashboard."""

from __future__ import annotations

import platform
from typing import Any

from .. import __version__
from . import contract
from .read_model import ReadModel, Snapshot


def summary(model: ReadModel, snapshot: Snapshot) -> dict[str, Any]:
    at = contract.utc_timestamp(snapshot.observed_at)
    checks = []

    def add(key, label, fact, states, page):
        state = states.get(fact["state"], "unknown")
        reason = fact["reason_code"] or (None if state == "ready" else f"{key}_{fact['state']}")
        checks.append({"check_id": key, "label": label, "state": state, "reason_code": reason,
                       "observed_at": fact["observed_at"], "target_page": page})

    add("service", "本机服务", snapshot.runtime.service,
        {"running": "ready", "stopped": "warning", "failed": "failed",
         "starting": "warning", "stopping": "warning"}, "connect")
    add("tunnel", "Tunnel", snapshot.runtime.tunnel,
        {"verified": "ready", "partial": "warning", "unverified": "not_checked", "failed": "failed"}, "connect")
    add("storage", "任务持久化", model.storage(snapshot),
        {"healthy": "ready", "disabled": "not_checked", "degraded": "warning",
         "read_only": "warning", "unavailable": "failed"}, "settings")
    checks.append({"check_id": "agent_provider", "label": "Agent provider 实测", "state": "not_checked",
                   "reason_code": "provider_not_tested", "observed_at": None, "target_page": "connect"})
    states = {item["state"] for item in checks}
    overall = next((level for level in ("failed", "warning", "unknown") if level in states), "warning")
    return {"checks": checks, "overall": overall, "observed_at": at,
            "versions": {"tiancheng": __version__, "python": platform.python_version(),
                         "platform": model.platform, "tunnel_client": None}}
