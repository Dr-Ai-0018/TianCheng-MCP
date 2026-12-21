"""Merged request pages: history store objects and indexed tool calls (C2-4b §3.5, §4.2, §4.6).

Both sides are ordered by ``(updated DESC, kind, id)``; the history store
uses its kinds ``job``, ``process`` and ``run``, the index uses ``call``. A
round's range is frozen on its first page as a rowid ceiling per side, and a
cursor carries a digest of the *visible* rows it has yet to return, per side.
A row is hidden when its call is represented by an object it created that
the history store holds (run > process > job, §4.2); hidden rows enter no
digest, so they can change freely, and a row that turns visible or hidden
invalidates the cursor while it is still ahead of it.

Everything here works on keys already read inside one snapshot per side;
nothing is read or written.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from typing import Any, Callable

from . import contract, request_timeline
from .request_history import _epoch
from .request_derive import call_title

_CURSOR_VERSION = 3
_KINDS = ("call", "job", "process", "run")
PRIORITY = {"run": 3, "process": 2, "job": 1}


class PageChanged(Exception):
    """A visible row the cursor has yet to return changed, or a side changed; reload the list."""


# ------------------------------------------------------------ visibility

def visibility(existing: set[tuple[str, str]], links: dict[tuple[str, str], str]
               ) -> tuple[Callable[[str], bool], Callable[[str, str], bool]]:
    """``(call_visible(invocation), object_visible(kind, id))`` for one pair of snapshots.

    Existence is by object id in the current history snapshot, never by rowid.
    """
    best: dict[str, int] = {}
    for (kind, object_id), creator in links.items():
        if kind in PRIORITY and (kind, object_id) in existing:
            best[creator] = max(best.get(creator, 0), PRIORITY[kind])

    def call_visible(invocation: str) -> bool:
        return invocation not in best

    def object_visible(kind: str, object_id: str) -> bool:
        creator = links.get((kind, object_id))
        return creator is None or best.get(creator, 0) <= PRIORITY.get(kind, 0)

    return call_visible, object_visible


# ----------------------------------------------------------------- pages

def _after(key: tuple[float, str, str]) -> Callable[[tuple], bool]:
    updated, kind, object_id = key
    return lambda row: (row[3] < updated or row[3] == updated and (row[1] > kind or row[1] == kind and row[2] > object_id))


def _digest(rows: list[tuple]) -> str:
    # One encoder call for the whole list: per-row encoding dominated a page at 50k calls.
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def plan(history: list[tuple] | None, calls: list[tuple] | None, links: dict[tuple[str, str], str],
         build_id: str | None, before: tuple | None, limit: int, now: float) -> dict[str, Any]:
    """Choose one page from both sides' keys.

    ``history`` and ``calls`` are ``(rowid, kind, id, updated, ...)`` for every
    row in the snapshot, or ``None`` for a side that could not be read; any
    trailing content enters the digests, so a row changed in place is seen.
    Returns
    the chosen keys in page order, the next cursor tuple and the round's
    snapshot time and total. Raises ``PageChanged`` when the cursor no longer
    describes these snapshots.
    """
    present = history is not None
    history, calls = history or [], calls or []
    call_visible, object_visible = visibility({(row[1], row[2]) for row in history}, links)
    if before is None:
        h_ceiling = max((row[0] for row in history), default=0)
        i_ceiling = max((row[0] for row in calls), default=0)
        snapshot_time = now
    else:
        _, _, _, h_present, h_ceiling, h_digest, i_build, i_ceiling, i_digest, snapshot_time, total = before
        if h_present != present or i_build != build_id:
            raise PageChanged("a source became readable, unreadable or was rebuilt")
    order = lambda row: (-row[3], row[1], row[2])  # noqa: E731
    h_rows = sorted((row for row in history if row[0] <= h_ceiling and object_visible(row[1], row[2])), key=order)
    i_rows = sorted((row for row in calls if row[0] <= i_ceiling and call_visible(row[2])), key=order)
    if before is None:
        total = len(h_rows) + len(i_rows)
    else:
        ahead = _after(before[:3])
        h_rows, i_rows = [row for row in h_rows if ahead(row)], [row for row in i_rows if ahead(row)]
        if _digest(h_rows) != h_digest or _digest(i_rows) != i_digest:
            raise PageChanged("a visible row ahead of the cursor changed")
    merged = sorted(h_rows + i_rows, key=order)
    page = merged[:limit]
    following = None
    if len(merged) > limit:
        last = page[-1]
        ahead = _after((last[3], last[1], last[2]))
        following = (last[3], last[1], last[2], present, h_ceiling, _digest([row for row in h_rows if ahead(row)]),
                     build_id, i_ceiling, _digest([row for row in i_rows if ahead(row)]), snapshot_time, total)
    return {"page": page, "next": following, "snapshot_time": snapshot_time, "total": total}


# ---------------------------------------------------------------- cursor

def encode_cursor(key: tuple) -> str:
    raw = json.dumps([_CURSOR_VERSION, *key], separators=(",", ":")).encode()
    return "pc_" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple:
    """The inverse of ``encode_cursor``; anything else, older versions included, raises ``ValueError``."""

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

    def count(number: object) -> bool:
        return type(number) is int and 0 <= number < 2**63

    def digest(text: object) -> bool:
        return isinstance(text, str) and re.fullmatch(r"[0-9a-f]{64}", text) is not None

    if (not isinstance(value, list) or len(value) != 12
            or type(value[0]) is not int or value[0] != _CURSOR_VERSION
            or not finite(value[1]) or not isinstance(value[2], str) or value[2] not in _KINDS
            or not isinstance(value[3], str) or not 1 <= len(value[3]) <= 128
            or type(value[4]) is not bool or not count(value[5]) or not digest(value[6])
            or not (value[7] is None or isinstance(value[7], str) and re.fullmatch(r"[0-9a-f]{32}", value[7]))
            or not count(value[8]) or not digest(value[9])
            or not finite(value[10]) or not 0 < value[10] < 253402300800 or not count(value[11])):
        raise ValueError("invalid cursor")
    return (float(value[1]), *value[2:10], float(value[10]), value[11])


# ------------------------------------------------------------- tool calls

def call_summary(row: dict[str, Any], observed_at: float) -> dict[str, Any] | None:
    """One indexed call as a RequestSummary (§4.4); ``None`` when its id cannot form a request_id."""

    invocation = row["invocation_id"]
    if not isinstance(invocation, str) or not contract.ID_PATTERNS["invocation_id"].fullmatch(invocation):
        return None
    created, finished = _epoch(row["created"]), _epoch(row["finished"])
    terminal = row["state"] in contract.TERMINAL_REQUEST_STATES
    return {
        "request_id": contract.request_id_for("tool_call", invocation), "kind": "tool_call",
        **dict.fromkeys(contract.INTERNAL_ID_FIELDS), "invocation_id": invocation,
        "tool": row["tool"], "title": call_title(row["tool"], row["reused_job_id"] is not None),
        "origin": row["origin"] if row["origin"] in contract.ORIGINS else "unknown",
        "caller_label": None, "agent_label": None,
        "state": row["state"], "state_reason": row["state_reason"],
        "observed_at": contract.utc_timestamp(observed_at),
        "created_at": contract.utc_timestamp(created if created is not None else row["updated"]),
        "updated_at": contract.utc_timestamp(row["updated"]),
        "finished_at": contract.utc_timestamp(finished) if finished is not None else None,
        "duration_ms": row["duration_ms"], "result_availability": "unavailable" if terminal else "pending",
        "generation": None, "needs_approval": False,
    }


def call_detail(row: dict[str, Any], facts: list[dict[str, Any]], observed_at: float) -> dict[str, Any] | None:
    """The summary and its timeline from one index read (§4.6, C2-4b-2 §3.2); the index keeps no
    parameters, results or event stream, so those stay empty."""

    head = call_summary(row, observed_at)
    if head is None:
        return None
    return {
        "summary": head, "parameters": [], "timeline": request_timeline.for_call(head, row, facts),
        "result": {"availability": head["result_availability"], "size_bytes": None, "expires_at": None,
                   "reason_code": None},
        "approvals": [], "actions": ["inspect"],
        "events": {"available_from_seq": 0, "next_seq": 0, "has_more": False},
        "redaction": "full",
    }
