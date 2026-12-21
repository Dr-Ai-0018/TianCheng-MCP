"""``tc records recent`` from the request index: the newest calls across all runs.

The segment scan behind ``ExecutionQuery.recent`` reads oldest first and
stops at 500 events, so once records grow it shows old calls. The request
index (the control plane's rebuildable cache under
``state/control-plane/request-index``) already knows every call; this brings
it up to date in a few budgeted rounds and lists calls newest first. Callers
fall back to the scan when this returns ``None``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import time
from typing import Any

from .. import runtime_admin
from ..execution_query import ExecutionQuery
from . import contract, request_merge
from .request_index import IndexUnavailable, RequestIndex
from .request_index_db import index_directory

CATCH_UP_SECONDS = 3.0
# The scan's --status names operation outcomes; the index keeps request states.
_STATUS = {"succeeded": "completed", "timed_out": "timeout"}


def _since(value: str) -> float:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def _received(call: dict[str, Any]) -> float:
    created = request_merge._epoch(call["created"])
    return created if created is not None else call["updated"] or 0.0


def recent(project_root: Path, local: Path | None, config: dict[str, Any], root: Path, *,
           limit: int, filters: dict[str, str]) -> dict[str, Any] | None:
    """The index-backed report, or ``None`` when the index cannot answer (use the scan)."""
    if not 1 <= limit <= 500 or set(filters) - {"tool", "status", "since"}:
        return None
    # The index directory is one per project state folder: only that project's own records may
    # (re)build it, so a query of records kept elsewhere never replaces the project's index.
    state = project_root.resolve() / "state"
    if not root.resolve().is_relative_to(state):
        return None
    workspace = Path(config["workspace"]) if isinstance(config.get("workspace"), str) else None
    try:
        since = _since(filters["since"]) if "since" in filters else None
        try:
            history = runtime_admin.resolve(project_root, local, str(workspace) if workspace else None,
                                            config_snapshot=config, environment=os.environ)[2]
        except (OSError, ValueError):
            history = None  # no history store to overlap with
        directory = index_directory(state, records_root=root, history_root=history,
                                    workspace=workspace)
        index = RequestIndex(directory, ExecutionQuery(root, workspace=workspace))
        deadline, report = time.monotonic() + CATCH_UP_SECONDS, {"caught_up": False}
        while time.monotonic() < deadline:
            report = index.catch_up()
            if report.get("caught_up") or "index_busy" in report.get("behind", ()):
                break
        view = index.snapshot()
    except (IndexUnavailable, OSError, ValueError):
        return None
    if view is None:
        return None
    status = _STATUS.get(filters.get("status", ""), filters.get("status"))
    calls = [call for call in view["calls"]
             if (not filters.get("tool") or call["tool"] == filters["tool"])
             and (not status or call["state"] == status)
             and (since is None or _received(call) >= since)]
    calls.sort(key=lambda call: (_received(call), call["row"]), reverse=True)
    return {"schema_version": 1, "source": "request_index", "items": [], "next_cursor": None, "cursor_gap": False,
            "scan_incomplete": not report.get("caught_up"), "records_incomplete": view["incomplete"],
            "total": len(calls), "quality": [],
            "calls": [{"created_at": contract.utc_timestamp(_received(call)), "tool": call["tool"], "state": call["state"],
                       "state_reason": call["state_reason"], "duration_ms": call["duration_ms"],
                       "operation_id": call["root_operation_id"], "invocation_id": call["invocation_id"],
                       "run_id": call["record_run"]} for call in calls[:limit]]}
