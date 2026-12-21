"""Write one finished source scan into the catalog database.

Shared by the per-file scanner (Codex, Claude Code) and the agy summary
scanner, so both keep the same generation, stale-removal and retry rules.
"""

from __future__ import annotations

from datetime import UTC, datetime
import sqlite3
import time
from typing import Any, Callable

_UPSERT = """
INSERT INTO catalog_files (
    source_id, provider, source_fingerprint, relative_path, size, mtime_ns,
    file_device, file_inode, fingerprint, parser_version, status, error_code,
    conversation_ref, native_session_id, title, cwd,
    created_at, updated_at, metadata_truncated
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(source_id, relative_path) DO UPDATE SET
    provider=excluded.provider,
    source_fingerprint=excluded.source_fingerprint,
    size=excluded.size,
    mtime_ns=excluded.mtime_ns,
    file_device=excluded.file_device,
    file_inode=excluded.file_inode,
    fingerprint=excluded.fingerprint,
    parser_version=excluded.parser_version,
    status=excluded.status,
    error_code=excluded.error_code,
    conversation_ref=excluded.conversation_ref,
    native_session_id=excluded.native_session_id,
    title=excluded.title,
    cwd=excluded.cwd,
    created_at=excluded.created_at,
    updated_at=excluded.updated_at,
    metadata_truncated=excluded.metadata_truncated
"""

_REFRESH = """
INSERT INTO catalog_refreshes (
    source_id, refreshed_at, partial, scanned_files,
    parsed_files, unchanged_files, skipped_files,
    error_files, removed_files
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(source_id) DO UPDATE SET
    refreshed_at=excluded.refreshed_at,
    partial=excluded.partial,
    scanned_files=excluded.scanned_files,
    parsed_files=excluded.parsed_files,
    unchanged_files=excluded.unchanged_files,
    skipped_files=excluded.skipped_files,
    error_files=excluded.error_files,
    removed_files=excluded.removed_files
"""

COUNT_KEYS = ("scanned_files", "parsed_files", "unchanged_files", "skipped_files", "error_files")


def store_scan(
    connection: sqlite3.Connection,
    *,
    source_id: str,
    provider: str,
    parser_version: int,
    updates: list[Any],
    seen: set[str],
    generation: str,
    scan_complete: bool,
    cycle_incomplete: bool,
    next_cursor: str | None,
    scan_fingerprint: str,
    counts: dict[str, int],
    check_cancel: Callable[[], None],
) -> dict[str, Any]:
    """Commit the scan in one transaction and return the refresh summary."""

    removed_files = 0
    refreshed_at = datetime.fromtimestamp(time.time(), UTC).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    for item in updates:
        check_cancel()
        connection.execute(_UPSERT, (
            item.source_id, item.provider, item.source_fingerprint, item.relative_path,
            item.size, item.mtime_ns, item.file_device, item.file_inode, item.fingerprint,
            parser_version, item.status, item.error_code, item.conversation_ref,
            item.native_session_id, item.title, item.cwd, item.created_at, item.updated_at,
            int(item.metadata_truncated),
        ))
    for relative_path in seen:
        check_cancel()
        connection.execute("UPDATE catalog_files SET scan_generation = ? WHERE source_id = ? AND relative_path = ?",
            (generation, source_id, relative_path))
    if scan_complete and not cycle_incomplete:
        stale = [str(row[0]) for row in connection.execute(
            "SELECT relative_path FROM catalog_files WHERE source_id = ? AND (scan_generation IS NULL OR scan_generation != ?)",
            (source_id, generation))]
        for relative_path in stale:
            check_cancel()
            connection.execute("DELETE FROM catalog_files WHERE source_id = ? AND relative_path = ?",
                (source_id, relative_path))
        removed_files = len(stale)
    retryable_files = connection.execute("SELECT COUNT(*) FROM catalog_files WHERE source_id = ? AND "
        "(status IN ('deferred', 'active-writing') OR error_code = 'metadata_read_failed')",
        (source_id,)).fetchone()[0]
    partial = not scan_complete or cycle_incomplete or retryable_files > 0
    connection.execute(_REFRESH, (source_id, refreshed_at, int(partial),
        *(counts[key] for key in COUNT_KEYS), removed_files))
    connection.execute("UPDATE catalog_refreshes SET scan_generation = ?, scan_cursor = ?, "
        "scan_fingerprint = ?, cycle_incomplete = ?, scan_complete = ?, retryable_files = ? WHERE source_id = ?",
        (generation, None if scan_complete else next_cursor, scan_fingerprint,
         int(cycle_incomplete), int(scan_complete), retryable_files, source_id))
    check_cancel()
    connection.commit()
    return {
        "source_id": source_id,
        "provider": provider,
        "state": "partial" if partial else "complete",
        "partial": partial,
        "scan_complete": scan_complete,
        "retryable_files": retryable_files,
        **{key: counts[key] for key in COUNT_KEYS},
        "removed_files": removed_files,
        "scanned_bytes": counts["scanned_bytes"],
        "refreshed_at": refreshed_at,
    }
