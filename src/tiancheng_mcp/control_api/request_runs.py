"""The runs table of the request index: one row per tc run folder, following its cover.

Discovery adds a run when it lists a producer inside it. Covers of runs not
yet ended are re-read a few at a time, at most every few seconds each; an
ended run's cover never changes again (only the maintenance pass seals one,
and that also ends it).
"""
from __future__ import annotations

from pathlib import Path
import sqlite3

from ..execution_query import run_cover
from .request_index_db import _transaction

RECHECK_SECONDS = 5
BATCH = 8


def refresh_runs(db: sqlite3.Connection, root: Path, now: float) -> None:
    """Read the covers of a few runs not yet ended, and drop runs left without producers."""
    due = [row[0] for row in db.execute(
        'SELECT run_id FROM runs WHERE closed=0 AND (checked IS NULL OR checked<=?) ORDER BY run_id LIMIT ?',
        (now - RECHECK_SECONDS, BATCH))]
    covers = {}
    for run_id in due:
        try:
            covers[run_id] = run_cover(root, run_id)
        except (OSError, ValueError):
            covers[run_id] = None  # rechecked later; its producers are still indexed
    with _transaction(db):
        for run_id, cover in covers.items():
            if cover is None:
                db.execute('UPDATE runs SET unreadable=1, checked=? WHERE run_id=?', (now, run_id))
                continue
            db.execute('UPDATE runs SET kind=?, started_at=?, closed=?, closed_at=?, end_reason=?, closed_by=?,'
                       ' live=?, unreadable=0, checked=? WHERE run_id=?',
                       (cover['kind'], cover['started_at'], int(cover['closed']), cover['closed_at'],
                        cover['end_reason'], cover['closed_by'],
                        None if cover['live'] is None else int(cover['live']), now, run_id))
        db.execute('DELETE FROM runs WHERE run_id NOT IN'
                   ' (SELECT record_run FROM producers WHERE record_run IS NOT NULL)')
