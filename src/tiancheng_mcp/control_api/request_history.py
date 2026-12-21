"""RequestSummary and RequestDetail from history store rows (``RuntimeQuery.requests``).

Only metadata is read, never a result body.  Arguments, commands and prompts
stay out: a title names the kind of work, not what was asked.  What the
store does not record is null rather than inferred: the caller, the MCP
invocation, the service generation (the store's own generation is not the
control plane's) and pending approvals (persisted runs drop them).
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import math
import re
from typing import Any

from . import contract
from .. import providers

# API kind -> RuntimeStore kind.  Sessions, media and artifacts are not requests.
STORE_KINDS = {"job": "job", "agent_run": "run", "process": "process"}
API_KINDS = {store: api for api, store in STORE_KINDS.items()}
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")  # schemas' ``code`` shape
_CURSOR_VERSION = 2


def _epoch(value: object) -> float | None:
    """Epoch seconds from a stored float or ISO 8601 text; anything else is unknown."""

    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return float(value)
    if isinstance(value, str) and len(value) <= 64:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        return moment.timestamp() if moment.tzinfo is not None else None
    return None


def _state(api_kind: str, row: dict[str, Any]) -> tuple[str, str | None]:
    metadata, status = row["metadata"], row["metadata"].get("status") or {}
    if api_kind == "job":
        state, reason = contract.map_request_state(
            "job", row["state"], cancel_requested=status.get("cancel_requested") is True)
    elif api_kind == "process":
        state, reason = contract.map_request_state("process", row["state"], exit_code=status.get("exit_code"))
    else:
        state, reason = contract.map_request_state(
            "agent_run", row["state"], cancel_requested=metadata.get("cancelled") is True)
    if reason is None and state in ("interrupted", "outcome_unknown"):
        recovered = metadata.get("recovery_reason")
        if recovered in contract.STATE_REASONS and state in contract.STATE_REASONS[recovered]:
            reason = recovered
        elif state == "outcome_unknown":
            reason = "outcome_not_recorded"
    return state, reason


def _times(api_kind: str, row: dict[str, Any]) -> tuple[float | None, float | None]:
    metadata, status = row["metadata"], row["metadata"].get("status") or {}
    if api_kind == "agent_run":
        return _epoch(metadata.get("created_epoch")), _epoch(metadata.get("ended_epoch"))
    if api_kind == "process":
        return _epoch(status.get("started_at")), _epoch(status.get("ended_at")) or _epoch(status.get("finished_at"))
    return _epoch(status.get("created_at")), _epoch(status.get("finished_at"))


def _availability(state: str, row: dict[str, Any]) -> str:
    if state not in contract.TERMINAL_REQUEST_STATES:
        return "pending"
    stored = row["availability"]
    if stored == "not_captured" and (state != "completed" or row["metadata"].get("result_unavailable_reason")):
        # Nothing was meant to be saved, or saving it failed: not a recording-mode choice.
        return "unavailable"
    return stored


def summary(row: dict[str, Any], observed_at: float) -> dict[str, Any] | None:
    """One store row as a RequestSummary; ``None`` when its id cannot form a request_id."""

    api_kind = API_KINDS[row["kind"]]
    if api_kind == "process" and row["metadata"].get("owner") != "process":
        return None  # Agent-owned processes are represented by their run, not a second request.
    ids = dict.fromkeys(contract.INTERNAL_ID_FIELDS)
    primary = contract.REQUEST_ID_RELATIONS[api_kind]["primary"]
    ids[primary] = row["id"]
    if api_kind == "agent_run":
        ids["session_id"] = row["parent"]
    if not all(isinstance(ids[k], str) and contract.ID_PATTERNS[k].fullmatch(ids[k])
               for k in contract.REQUEST_ID_RELATIONS[api_kind]["required"]):
        return None
    state, reason = _state(api_kind, row)
    created, finished = _times(api_kind, row)
    measured_times = created is not None and finished is not None
    recorded_finish = finished
    updated = row["updated"]
    created = created if created is not None else updated
    terminal = state in contract.TERMINAL_REQUEST_STATES
    if not terminal or (state == "outcome_unknown" and finished is None):
        finished = None
    elif finished is None:
        # Expiration is computed at read time, not a terminal write to the row.
        finished = (_epoch(row.get("expires")) or updated) if state == "expired" else updated
    duration = (round((finished - created) * 1000)
                if measured_times and finished is not None and finished >= created else None)
    if api_kind == "job":
        status = row["metadata"].get("status") or {}
        started, measured = _epoch(status.get("started_at")), status.get("duration_ms")
        duration = None
        if (terminal and state != "outcome_unknown" and started is not None
                and (state != "expired" or recorded_finish is not None)):
            if type(measured) in (int, float) and 0 <= measured < 2**53:
                duration = round(measured)
            elif recorded_finish is not None and recorded_finish >= started:
                duration = round((recorded_finish - started) * 1000)
    operation = row["metadata"].get("operation")
    if api_kind == "job":
        tool = operation if isinstance(operation, str) and _CODE.fullmatch(operation) else "job"
        title = f"后台任务：{tool}"
    elif api_kind == "agent_run":
        tool = "agent_run"
        agent = providers.short_label(row.get("provider"))
        title = f"Agent 运行（{agent}）" if agent else "Agent 运行"
    else:
        tool, title = "process_start", "本机进程"
    return {
        "request_id": contract.request_id_for(api_kind, row["id"]), "kind": api_kind, **ids,
        "tool": tool, "title": title, "origin": "unknown", "caller_label": None,
        "agent_label": providers.short_label(row.get("provider")) if api_kind == "agent_run" else None,
        "state": state, "state_reason": reason,
        "observed_at": contract.utc_timestamp(observed_at), "created_at": contract.utc_timestamp(created),
        "updated_at": contract.utc_timestamp(updated),
        "finished_at": contract.utc_timestamp(finished) if finished is not None else None,
        "duration_ms": duration, "result_availability": _availability(state, row),
        "generation": None, "needs_approval": False,
    }


def detail(row: dict[str, Any], observed_at: float) -> dict[str, Any] | None:
    """The summary plus what the store can say; parameters and events are not read, and the
    caller adds the timeline from the final summary (``request_timeline.for_object``)."""

    head = summary(row, observed_at)
    if head is None:
        return None
    metadata = row["metadata"]
    reason = metadata.get("recovery_reason") or metadata.get("result_unavailable_reason")
    actions = [a for a in _actions(head, row) if a in contract.REQUEST_ACTIONS]
    return {
        "summary": head, "parameters": [], "timeline": [],
        "result": {"availability": head["result_availability"], "size_bytes": None, "expires_at": None,
                   "reason_code": reason if isinstance(reason, str) and _CODE.fullmatch(reason) else None},
        "approvals": [], "actions": actions,
        "events": {"available_from_seq": 0, "next_seq": 0, "has_more": False},
        "redaction": "full",
    }


def _actions(head: dict[str, Any], row: dict[str, Any]) -> list[str]:
    """The store's own recovery actions (``RuntimeStore.get``); never a retry or replay."""

    if head["state"] not in contract.TERMINAL_REQUEST_STATES:
        return ["inspect"]
    return list(row.get("actions") or ["inspect"])


# --------------------------------------------------------------- cursor

def encode_cursor(key: tuple[float, str, str, int, str, float, int]) -> str:
    """Last key, rowid watermark, digest of the unreturned rows, snapshot time, total."""
    raw = json.dumps([_CURSOR_VERSION, *key], separators=(",", ":")).encode()
    return "pc_" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[float, str, str, int, str, float, int]:
    """The inverse of ``encode_cursor``; anything else raises ``ValueError``."""

    if not isinstance(cursor, str) or not contract.ID_PATTERNS["page_cursor"].fullmatch(cursor):
        raise ValueError("invalid cursor")
    text = cursor[3:]
    try:
        value = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("invalid cursor") from None
    def finite(number: object) -> bool:
        try:
            return type(number) in (int, float) and math.isfinite(number)
        except OverflowError:
            return False

    if (not isinstance(value, list) or len(value) != 8
            or type(value[0]) is not int or value[0] != _CURSOR_VERSION
            or not finite(value[1]) or not isinstance(value[2], str) or value[2] not in API_KINDS
            or not isinstance(value[3], str) or not 1 <= len(value[3]) <= 128
            or type(value[4]) is not int or not 0 <= value[4] < 2**63
            or not isinstance(value[5], str) or not re.fullmatch(r"[0-9a-f]{64}", value[5])
            or not finite(value[6]) or not 0 < value[6] < 253402300800
            or type(value[7]) is not int or not 0 <= value[7] < 2**63):
        raise ValueError("invalid cursor")
    return float(value[1]), value[2], value[3], value[4], value[5], float(value[6]), value[7]
