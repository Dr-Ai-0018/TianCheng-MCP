"""Launches: one tc start until it stops, with its reconnects and tool calls.

A launch is one ``runs/<run_id>`` folder of the execution records; each
writing process in it (the supervisor, and the MCP server once per
connection) is an attempt. Everything here is read from the request index and
from ``usage.json`` (written by ``execution_maintenance``); nothing is
written. Producers of the legacy flat layout belong to no launch.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from .. import execution_maintenance
from ..execution_config import CaptureSettings
from . import contract, request_merge
from .request_index import IndexUnavailable, RequestIndex

LAUNCH_LIMIT = 100
DETAIL_REQUESTS = 200
_STORAGE_MESSAGES = {
    "storage_over_threshold": "执行记录已超过提醒阈值，可在 tc 启动时选择开启自动清理。",
    "crash_storm": "最近一小时 tc 启动次数异常多，可能在反复崩溃重启。",
    "unsafe_record_folders": "有执行记录文件夹的权限或链接不安全，已跳过，请检查。",
}


def open_index(model, snapshot) -> tuple[RequestIndex | None, Path | None, str | None]:
    """``(index, records root, reason it is unavailable)``; no index and no reason when nothing is recorded yet."""
    config = snapshot.config
    try:
        settings = CaptureSettings.parse(config.get("observability"))
    except (ValueError, TypeError):
        return None, None, "execution_records_unreadable"
    if settings.mode == "off":
        return None, None, "execution_records_off"
    workspace = config.get("workspace") if isinstance(config.get("workspace"), str) else None
    try:
        root = settings.root(model.project_root)
        if not root.exists():
            return None, root, None
        return model._request_index(root, workspace, config), root, None
    except IndexUnavailable as failed:
        return None, None, failed.reason
    except (OSError, ValueError):
        return None, None, "request_index_unreadable"


def _stamp(value: Any) -> str | None:
    if isinstance(value, (int, float)):
        return contract.utc_timestamp(value)
    if isinstance(value, str):
        try:
            return contract.utc_timestamp(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    return None


def _state(live: Any, closed: Any) -> str:
    return "ended" if closed else "running" if live == 1 else "unknown"


def _origin(value: Any) -> str:
    return value if value in contract.ORIGINS else "unknown"


def _attempt(row: dict[str, Any]) -> dict[str, Any]:
    health = json.loads(row["health"] or "{}")
    return {"attempt_id": "attempt_" + row["producer_id"], "origin": _origin(row["origin"]),
            "state": _state(row["live"], row["closed"]), "started_at": _stamp(row["started_at"]),
            "ended_at": _stamp(row["closed_at"]) if row["closed"] else None,
            "shutdown_incomplete": health.get("shutdown_incomplete") is True}


def _launch(run: dict[str, Any], attempts: list[dict[str, Any]], counts: tuple[int, int]) -> dict[str, Any]:
    mcp = sum(1 for row in attempts if row["origin"] == "mcp")
    incomplete = bool(run["unreadable"]) or any(
        row["read_issue"] or row["unreadable"] or json.loads(row["health"] or "{}").get("shutdown_incomplete")
        for row in attempts)
    started = run["started_at"] if run["started_at"] is not None else int(run["run_id"][:12], 16) / 1000
    return {"launch_id": "launch_" + run["run_id"], "kind": _origin(run["kind"]),
            "state": _state(run["live"], run["closed"]),
            "end_reason": run["end_reason"] if run["closed"] else None,
            "closed_by": run["closed_by"] if run["closed"] else None,
            "started_at": _stamp(started), "ended_at": _stamp(run["closed_at"]) if run["closed"] else None,
            "attempts": len(attempts), "reconnects": max(0, mcp - 1),
            "requests": counts[0], "failed": counts[1], "incomplete": incomplete}


class LaunchesUnavailable(Exception):
    """A launch read failed with an API error code and a reason (as ``read_model.HistoryUnavailable``)."""

    def __init__(self, code: str, reason: str | None = None) -> None:
        super().__init__(code)
        self.code, self.reason = code, reason


def _read(model, snapshot, warnings: list[dict[str, Any]] | None
          ) -> tuple[RequestIndex | None, dict[str, Any] | None, Path | None]:
    """One budgeted catch-up round, then the runs; nothing before the first record is written.

    Counts read before the index caught up are partial, so that is said as a warning (as for requests).
    """
    index, root, reason = open_index(model, snapshot)
    if reason is not None:
        raise LaunchesUnavailable("STATE_DISABLED" if reason == "execution_records_off" else "STATE_NOT_READY",
                                  reason)
    if index is None:
        return None, None, root
    try:
        report = index.catch_up()
        found = index.runs()
    except IndexUnavailable as failed:
        raise LaunchesUnavailable("STATE_NOT_READY", failed.reason) from None
    if warnings is not None and (found is None or not report["caught_up"]):
        warnings.append(model._warning("REQUEST_INDEX_BEHIND"))
    return index, found, root


def _launches(found: dict[str, Any] | None) -> list[dict[str, Any]]:
    if found is None:
        return []
    by_run: dict[str, list[dict[str, Any]]] = {}
    for row in found["attempts"]:
        by_run.setdefault(row["record_run"], []).append(row)
    return [_launch(run, by_run.get(run["run_id"], []), found["counts"].get(run["run_id"], (0, 0)))
            for run in found["runs"]]


def record_storage(root: Path | None) -> dict[str, Any] | None:
    """The maintenance pass's last report, or None before the first pass."""
    try:
        usage = execution_maintenance.read_usage(root) if root is not None else None
    except (OSError, ValueError):
        return None
    if not isinstance(usage, dict) or not isinstance(usage.get("total_bytes"), int):
        return None
    measured = _stamp(usage.get("measured_at"))
    if measured is None:
        return None
    return {"measured_at": measured, "total_bytes": usage["total_bytes"],
            "warn_total_bytes": int(usage.get("warn_total_bytes") or 0), "runs": int(usage.get("runs") or 0),
            "attempts": int(usage.get("attempts") or 0), "legacy_producers": int(usage.get("legacy_producers") or 0),
            "oldest_run_at": _stamp(usage.get("oldest_run_at")), "auto_cleanup": usage.get("auto_cleanup") is True,
            "warnings": [code for code in usage.get("warnings") or [] if code in _STORAGE_MESSAGES]}


def page(model, snapshot, warnings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """LaunchPage: newest launches first, at most ``LAUNCH_LIMIT``."""
    _, found, root = _read(model, snapshot, warnings)
    launches = _launches(found)
    legacy = found["counts"].get(None, (0, 0))[0] if found else 0
    return {"items": launches[:LAUNCH_LIMIT], "total": len(launches), "legacy_requests": legacy,
            "storage": record_storage(root), "snapshot_time": contract.utc_timestamp(snapshot.observed_at)}


def detail(model, snapshot, launch_id: str, warnings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """LaunchDetail of an indexed launch."""
    if not contract.ID_PATTERNS["launch_id"].fullmatch(launch_id):
        raise LaunchesUnavailable("INVALID_REQUEST")
    run_id = launch_id.removeprefix("launch_")
    index, found, _ = _read(model, snapshot, warnings)
    launch = next((item for item in _launches(found) if item["launch_id"] == launch_id), None)
    if launch is None:
        raise LaunchesUnavailable("LAUNCH_NOT_FOUND")
    try:
        view = index.snapshot()
    except IndexUnavailable as failed:
        raise LaunchesUnavailable("STATE_NOT_READY", failed.reason) from None
    def received(call: dict[str, Any]) -> tuple[float, int]:  # newest first by when it arrived, as the list shows
        created = request_merge._epoch(call["created"])
        return (created if created is not None else call["updated"] or 0.0, call["row"])

    calls = sorted((call for call in (view["calls"] if view else []) if call["record_run"] == run_id),
                   key=received, reverse=True)
    requests = [item for item in (request_merge.call_summary(call, snapshot.observed_at)
                                  for call in calls[:DETAIL_REQUESTS]) if item is not None]
    return {"launch": launch, "attempts": [_attempt(row) for row in found["attempts"] if row["record_run"] == run_id],
            "requests": requests, "requests_truncated": len(calls) > DETAIL_REQUESTS}


def attention(model, snapshot) -> list[dict[str, Any]]:
    """Dashboard attention items for the record storage warnings of the last maintenance pass."""
    _, root, _ = open_index(model, snapshot)
    storage = record_storage(root)
    return [{"code": code, "severity": "warning", "message": _STORAGE_MESSAGES[code], "target_page": "requests",
             "request_id": None, "setting_id": None} for code in (storage["warnings"] if storage else [])]
