"""Request detail timelines from recorded evidence only (C2-4b-2 §3).

A step the service never records on its own (a permission check that passed,
waiting for approval) is left out rather than invented. Every step's state
follows from the summary's state, so a timeline never contradicts its summary.
"""
from __future__ import annotations

from typing import Any

from . import contract
from .request_history import _epoch

_REASONS = {
    "server_restart": "服务在运行中重启，结果未知",
    "outcome_not_recorded": "没有记录到结果",
    "launch_outcome_unconfirmed": "启动结果未确认",
    "unrecognized_backend_state": "后端状态无法识别",
}
_OUTCOMES = {"succeeded": "成功", "failed": "失败", "cancelled": "已取消", "timed_out": "超时", "unknown": "结果未知"}


def _step(phase: str, state: str, at: float | str | None = None, note: str | None = None) -> dict[str, Any]:
    moment = _epoch(at)  # recorded stamps come in several ISO 8601 spellings
    return {"phase": phase, "state": state, "at": contract.utc_timestamp(moment) if moment is not None else None,
            "note": note}


def tail(summary: dict[str, Any], began: bool | None
         ) -> tuple[tuple[str | None, str | None], tuple[str, str | None]]:
    """``((running state, note), (result state, note))`` for a summary.

    ``began`` is True when a start is recorded, False when not starting is
    recorded, None when neither is; only a cancelled or expired request needs
    it, and with None its running state is None: the step is left out rather
    than claimed either way.
    """

    state, reason = summary["state"], summary["state_reason"]
    if state == "accepted":
        return ("pending", None), ("pending", None)
    if state == "running":
        return ("current", None), ("pending", None)
    if state == "cancel_requested":
        return ("current", "已请求取消"), ("pending", None)
    if state == "completed":
        return ("done", None), ("done", None)
    if state == "failed":
        if reason == "access_denied":
            return ("skipped", None), ("failed", "已拒绝")
        return ("done", None), ("failed", "退出码非零" if reason == "exit_code_nonzero" else "执行失败")
    if state == "timeout":
        return ("done", None), ("failed", "超时")
    if state in ("cancelled", "expired"):
        running = {True: "done", False: "skipped", None: None}[began]
        return (running, None), ("failed", "已取消" if state == "cancelled" else "已过期")
    # interrupted, outcome_unknown
    return ("failed", _REASONS.get(reason, "没有记录到结果")), ("skipped", None)


def _lifecycle(facts: list[dict[str, Any]], root: str | None) -> str | None:
    """The latest lifecycle fact of the process or agent run a start call launched (Q10)."""

    note = None
    for fact in facts:
        if fact["origin_invocation_id"] is not None or root is None or fact["parent_operation_id"] != root:
            continue
        outcome = _OUTCOMES.get(fact["operation_outcome"] or "unknown", "结果未知")
        if fact["kind"] == "process" and fact["process_owner"] == "process":
            if fact["phase"] == "started":
                note = "进程已启动"
            elif fact["phase"] == "completed":
                note = f"进程已结束（{outcome}）"
        elif fact["kind"] == "agent" and fact["run_id"]:
            # validated comes before the process exists; only started proves a launch.
            if fact["phase"] == "validated":
                note = "启动校验已通过，尚未确认启动"
            elif fact["phase"] == "started":
                note = "Agent 运行已开始"
            elif fact["phase"] == "failed":
                note = "Agent 启动失败"  # launch_failed: the run never started
            elif fact["phase"] == "completed":
                note = f"Agent 运行已结束（{outcome}）"
    return note


def for_object(summary: dict[str, Any], row: dict[str, Any]) -> list[dict[str, Any]]:
    """A job's, process's or agent run's steps from the times its history row records (§3.3).

    The creating call's facts live in the other source's snapshot and are not spliced in.
    """

    metadata, status = row["metadata"], row["metadata"].get("status") or {}
    if summary["kind"] == "job":
        # The job manager writes started_at when the job starts, with its state.
        received, started = status.get("created_at"), status.get("started_at")
        began = _epoch(started) is not None
    elif summary["kind"] == "process":
        # The intent row is written before launch with started_at and no pid;
        # only a pid shows the process was created.
        received = status.get("started_at")
        launched = type(status.get("pid")) is int
        started, began = (received, True) if launched else (None, None)
    else:
        # created_epoch reserves the run before launch and no start time is stored.
        received, started, began = metadata.get("created_epoch"), None, None
    (running, running_note), (result, result_note) = tail(summary, began)
    return _steps([_step("received", "done", received), _step("running", running, started, running_note),
                   _step("result", result, summary["finished_at"], result_note)])


def _steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [step for step in steps if step["state"] is not None]


def for_call(summary: dict[str, Any], call: dict[str, Any], facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A tool call's steps from its index facts (§3.2); ``facts`` are ordered by occurrence."""

    root = call["root_operation_id"]

    def first(kind: str, phase: str) -> dict[str, Any] | None:
        return next((fact for fact in facts if fact["kind"] == kind and fact["phase"] == phase
                     and fact["origin_invocation_id"] is None and fact["operation_id"] == root), None)

    received, denied, started = first("tool", "received"), first("tool", "denied"), first("tool", "started")
    reused = next((fact for fact in facts if fact["kind"] == "job" and fact["phase"] == "reused"
                   and fact["origin_invocation_id"] is not None), None)
    handoff = any(fact["kind"] == "tool" and fact["phase"] == "handoff" for fact in facts)
    steps = [_step("received", "done", received and received["occurred_at"],
                   "接收记录已淘汰" if received is None else None)]
    if denied is not None:
        steps.append(_step("permission_checked", "failed", denied["occurred_at"], "权限检查未通过"))
    # A recorded tool end always follows its start, so a missing start was lost, not skipped.
    (running, running_note), (result, result_note) = tail(summary, True if started or reused else None)
    if reused is not None:
        running_note = running_note or "复用已有任务"
    elif handoff:
        running_note = running_note or "已转为后台任务"
    began = started or reused
    steps.append(_step("running", running, began and began["occurred_at"], running_note))
    lifecycle = _lifecycle(facts, root)
    note = "；".join(part for part in (result_note, lifecycle) if part) or None
    steps.append(_step("result", result, summary["finished_at"], note))
    return _steps(steps)
