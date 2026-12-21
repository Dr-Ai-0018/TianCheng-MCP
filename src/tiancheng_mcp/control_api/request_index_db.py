"""Request index storage: schema, location checks and small SQLite helpers.

Shared by the scheduler (``request_index``), the fragment readers
(``request_phases``) and call derivation (``request_derive``).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3

from ..execution_paths import checked_path, private_directory, validate_private

# Also moves when derived state changes meaning: 5 rebuilds the eviction bounds
# version 4 may have under-recorded (C2-4b-2 §2.4).
# 6 adds the run each producer and call belongs to (one folder per tc run).
SCHEMA_VERSION = 6
_DATABASE = 'index.sqlite3'
_SIDECARS = ('index.sqlite3-wal', 'index.sqlite3-shm')
_UNREAD = ("pending_delete=0 AND unavailable=0 AND read_offset<size_listed"
           " AND NOT (tail IS NOT NULL AND size_listed<=tail_size)")

_SCHEMA = (
    'CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)',
    'CREATE TABLE producers(producer_id TEXT PRIMARY KEY, state TEXT NOT NULL, phase TEXT NOT NULL,'
    ' closed INTEGER NOT NULL DEFAULT 0, live INTEGER, health TEXT, synced_seq_seen INTEGER,'
    ' unreadable INTEGER NOT NULL DEFAULT 0, listing TEXT, listing_truncated INTEGER NOT NULL DEFAULT 0,'
    ' listed_epoch INTEGER NOT NULL DEFAULT 0, read_issue INTEGER NOT NULL DEFAULT 0, verify_after TEXT,'
    ' closed_at REAL, record_run TEXT, origin TEXT, started_at REAL)',
    'CREATE INDEX producers_run ON producers(record_run) WHERE record_run IS NOT NULL',
    # One tc run (runs/<run_id>/run.json); producers in the legacy flat folder have none.
    'CREATE TABLE runs(run_id TEXT PRIMARY KEY, kind TEXT, started_at REAL, closed INTEGER NOT NULL DEFAULT 0,'
    ' closed_at REAL, end_reason TEXT, closed_by TEXT, live INTEGER, unreadable INTEGER NOT NULL DEFAULT 0,'
    ' checked REAL)',
    'CREATE TABLE segments(producer_id TEXT NOT NULL, name TEXT NOT NULL, first_event_id TEXT,'
    ' read_offset INTEGER NOT NULL DEFAULT 0, size_seen INTEGER NOT NULL DEFAULT 0,'
    ' size_listed INTEGER NOT NULL DEFAULT 0, corrupt_lines INTEGER NOT NULL DEFAULT 0,'
    ' rereads INTEGER NOT NULL DEFAULT 0, pending_delete INTEGER NOT NULL DEFAULT 0,'
    ' unavailable INTEGER NOT NULL DEFAULT 0, tail TEXT, tail_size INTEGER, recovery_offset INTEGER,'
    # final: listed while not its producer's newest segment (or the producer was
    # closed), so it had rotated and mtime_listed is its last write.
    ' mtime_listed REAL, final INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(producer_id, name))',
    'CREATE TABLE facts(producer_id TEXT NOT NULL, seq INTEGER NOT NULL, segment TEXT NOT NULL,'
    ' invocation_id TEXT NOT NULL, operation_id TEXT, parent_operation_id TEXT, origin_invocation_id TEXT,'
    ' kind TEXT NOT NULL, phase TEXT NOT NULL, tool TEXT, origin TEXT, operation_outcome TEXT,'
    ' invocation_outcome TEXT, occurred_at TEXT NOT NULL, job_id TEXT, process_id TEXT,'
    ' process_owner TEXT, run_id TEXT, scope TEXT, PRIMARY KEY(producer_id, seq))',
    'CREATE INDEX facts_invocation ON facts(invocation_id)',
    'CREATE INDEX facts_segment ON facts(producer_id, segment)',
    'CREATE INDEX facts_job ON facts(job_id) WHERE job_id IS NOT NULL',
    'CREATE TABLE links(object_kind TEXT NOT NULL, object_id TEXT NOT NULL,'
    ' creator_invocation_id TEXT NOT NULL, PRIMARY KEY(object_kind, object_id))',
    # AUTOINCREMENT: a dropped call's number is never reused, so a page's ceiling
    # keeps every later call out. A changed call keeps its number; pages compare
    # `digest`, a hash of every column before it.
    'CREATE TABLE calls(invocation_id TEXT NOT NULL UNIQUE, updated REAL NOT NULL, created TEXT, tool TEXT,'
    ' origin TEXT, state TEXT NOT NULL, state_reason TEXT, finished TEXT, duration_ms INTEGER,'
    ' root_operation_id TEXT, reused_job_id TEXT, response TEXT, partial INTEGER NOT NULL DEFAULT 0,'
    ' record_run TEXT, digest TEXT NOT NULL, row INTEGER PRIMARY KEY AUTOINCREMENT)',
    'CREATE INDEX calls_run ON calls(record_run) WHERE record_run IS NOT NULL',
    'CREATE INDEX calls_reused ON calls(reused_job_id) WHERE reused_job_id IS NOT NULL',
    'CREATE INDEX links_creator ON links(creator_invocation_id)',
    'CREATE TABLE losses(producer_id TEXT NOT NULL, seq INTEGER NOT NULL, segment TEXT NOT NULL,'
    ' first_seq INTEGER, last_seq INTEGER, dropped INTEGER, PRIMARY KEY(producer_id, seq))',
    'CREATE INDEX losses_segment ON losses(producer_id, segment)',
    'CREATE TABLE seen(producer_id TEXT PRIMARY KEY)',
)


class IndexUnavailable(Exception):
    """The index or the execution records cannot be read; ``reason`` is a registered code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _overlaps(first: Path, second: Path) -> bool:
    a, b = Path(os.path.normcase(os.path.abspath(first))), Path(os.path.normcase(os.path.abspath(second)))
    return a == b or a in b.parents or b in a.parents


def index_directory(state_dir: Path, *, records_root: Path, history_root: Path | None = None,
                    workspace: Path | None = None) -> Path:
    """Validate, then create, ``state_dir/control-plane/request-index``.

    Every check runs before anything is created, so a refused location gets
    no files at all.
    """
    state_dir = checked_path(state_dir)
    parent = state_dir / 'control-plane'
    path = checked_path(parent / 'request-index', state_dir)
    for other in (records_root, history_root, workspace):
        if other is not None and _overlaps(path, other):
            raise PermissionError('Request index overlaps service data or the workspace')
    for directory in (parent, path):
        if directory.exists():
            validate_private(directory, directory=True)
    for name in (_DATABASE, *_SIDECARS, 'index.lock'):
        if (path / name).exists():
            validate_private(path / name)
    return private_directory(path, state_dir)


def _busy(error: sqlite3.DatabaseError) -> bool:
    return getattr(error, 'sqlite_errorcode', 0) & 0xff in (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED


class _transaction:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def __enter__(self):
        self.db.execute('BEGIN IMMEDIATE')

    def __exit__(self, kind, *_):
        self.db.execute('ROLLBACK' if kind else 'COMMIT')


def _trusted(retention: dict | None) -> bool:
    """Retention counters that can identify a generation; unreadable or malformed ones cannot."""
    return retention is not None and all(type(retention.get(key)) is int
                                         for key in ('generation', 'removed_segments_total'))


def _get(db: sqlite3.Connection, key: str, default=None):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return default if row is None else json.loads(row[0])


def _set(db: sqlite3.Connection, key: str, value) -> None:
    db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, json.dumps(value)))


def _evicted(db: sqlite3.Connection, bound: float) -> None:
    _set(db, 'evicted_through', max(_get(db, 'evicted_through') or 0, bound))


def _refresh_issue(db: sqlite3.Connection, pid: str) -> int:
    """Persist read-side problems with the facts: corrupt lines, rereads, unfinished
    evictions, unavailable segments, stuck tails, truncated lists and unreadable metadata."""
    db.execute("UPDATE producers SET read_issue=unreadable+listing_truncated+(SELECT coalesce(sum("
               "corrupt_lines+rereads+(pending_delete>0)+unavailable+(coalesce(tail,'') IN ('overlong','incomplete'))"
               "),0) FROM segments WHERE producer_id=?) WHERE producer_id=?", (pid, pid))
    return db.execute('SELECT read_issue FROM producers WHERE producer_id=?', (pid,)).fetchone()[0]


def _coverage(db: sqlite3.Connection, pid: str) -> tuple | None:
    """Everything of a producer that `_liveness` reads, to notice when its calls need recomputing."""
    row = db.execute('SELECT closed, live, health, read_issue, listing IS NULL, listed_epoch FROM producers'
                     ' WHERE producer_id=?', (pid,)).fetchone()
    return None if row is None else tuple(row)
