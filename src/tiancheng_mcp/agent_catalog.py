"""Bounded, incremental metadata index for approved local agent sources."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import threading
import time
from typing import Any
import uuid

from .agent_catalog_metadata import (
    AgentCatalogError, FileHistory, SummaryHistory, _IndexedFile, _conversation_ref, _file_identity,
    _iso_from_epoch, _read_metadata_bytes,
)
from .agent_catalog_schema import connect_catalog
from .agent_catalog_store import COUNT_KEYS, store_scan
from .agent_sources import CATALOG_PROVIDERS, AgentSource, AgentSourcePolicy
from .catalog_storage import catalog_lock
from .jobs import JobCancelled
from .providers import history_reader
from .security import WorkspaceSecurityError


AGENT_CATALOG_PARSER_VERSION = 1
MAX_CATALOG_RESULTS = 200
DEFAULT_CATALOG_OUTPUT_BYTES = 128 * 1024
MAX_CATALOG_OUTPUT_BYTES = 512 * 1024
_CONVERSATION_REF = re.compile(r"convref_[0-9a-f]{32}")




def _is_candidate(source: AgentSource, relative_path: str) -> bool:
    path = PureWindowsPath(relative_path.replace("/", "\\"))
    lowered = [part.casefold() for part in path.parts]
    if any(part.startswith(".") and part not in {".", ".."} for part in lowered):
        return False
    reader = history_reader(source.provider)
    return isinstance(reader, FileHistory) and reader.is_candidate(path, lowered)


def _file_mark(status: os.stat_result) -> list[int]:
    """Size and mtime of a conversation file, to notice changes made outside tc."""
    return [status.st_size, status.st_mtime_ns]


def _ready_row(catalog: AgentCatalog, ref: str) -> sqlite3.Row:
    if not isinstance(ref, str) or not _CONVERSATION_REF.fullmatch(ref):
        raise AgentCatalogError("conversation_ref is invalid")
    if not catalog.database_path.exists():
        raise FileNotFoundError("Agent conversation was not found")
    with catalog._lock, closing(catalog._connect()) as connection:
        row = connection.execute(
            "SELECT * FROM catalog_files WHERE conversation_ref = ? AND status = 'ready'",
            (ref,),
        ).fetchone()
    if row is None:
        raise FileNotFoundError("Agent conversation was not found")
    return row


class AgentCatalog:
    """SQLite-backed metadata-only catalog with per-source isolation."""

    def __init__(self, database_path: str | Path, workspace_root: str | Path) -> None:
        self.database_path = Path(database_path)
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        database_resolved = self.database_path.resolve(strict=False)
        if database_resolved == self.workspace_root or self.workspace_root in database_resolved.parents:
            raise ValueError("Agent catalog database must be outside the workspace")
        self._lock = catalog_lock(self.database_path)

    def _connect(self) -> sqlite3.Connection:
        return connect_catalog(self.database_path)

    def _existing(self, source_id: str) -> dict[str, sqlite3.Row]:
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM catalog_files WHERE source_id = ?", (source_id,)
            ).fetchall()
        return {str(row["relative_path"]): row for row in rows}

    @staticmethod
    def _cancel_if_requested(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelled("Agent catalog refresh was cancelled")

    def refresh(
        self,
        policy: AgentSourcePolicy,
        source_id: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            source = policy.get(source_id)
            reader = history_reader(source.provider)
            if isinstance(reader, SummaryHistory):
                return _refresh_summaries(self, source, reader, cancel_event)
            return self._refresh_locked(policy, source_id, cancel_event=cancel_event)

    def _refresh_locked(
        self,
        policy: AgentSourcePolicy,
        source_id: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        source = policy.get(source_id)
        file_reader = history_reader(source.provider)  # _is_candidate admits only FileHistory sources
        jail = source.jail()
        started = time.monotonic()
        deadline = started + source.max_refresh_seconds
        existing = self._existing(source.source_id)
        scan_fingerprint = hashlib.sha256(json.dumps(
            [source.binding_fingerprint, AGENT_CATALOG_PARSER_VERSION, source.as_dict()["limits"]],
            sort_keys=True).encode("utf-8")).hexdigest()
        with self._lock, closing(self._connect()) as connection:
            previous_scan = connection.execute("SELECT * FROM catalog_refreshes WHERE source_id = ?",
                (source.source_id,)).fetchone()
        resume = (previous_scan is not None and previous_scan["scan_cursor"] is not None
            and previous_scan["scan_fingerprint"] == scan_fingerprint)
        cursor = previous_scan["scan_cursor"] if resume else None
        generation = previous_scan["scan_generation"] if resume else uuid.uuid4().hex
        cycle_incomplete = bool(previous_scan["cycle_incomplete"]) if resume else False
        def scan_key(relative: str) -> tuple[tuple[str, ...], str]:
            parts = Path(relative).parts
            return parts[:-1], parts[-1]
        cursor_key = scan_key(cursor) if cursor else None
        next_cursor = cursor
        seen: set[str] = set()
        updates: list[_IndexedFile] = []
        scanned_files = 0
        parsed_files = 0
        unchanged_files = 0
        skipped_files = 0
        error_files = 0
        scanned_bytes = 0
        inspected_entries = 0
        partial = False
        max_entries = min(200_000, max(1_000, source.max_files * 20))
        walk_errors: list[OSError] = []

        for current, directories, files in os.walk(
            source.root,
            topdown=True,
            onerror=walk_errors.append,
            followlinks=False,
        ):
            self._cancel_if_requested(cancel_event)
            if time.monotonic() >= deadline:
                partial = True
                break
            current_path = Path(current)
            safe_directories: list[str] = []
            for directory in sorted(directories):
                if cursor_key is not None:
                    child_parts = (current_path / directory).relative_to(source.root).parts
                    cursor_parent = cursor_key[0]
                    if child_parts < cursor_parent and cursor_parent[:len(child_parts)] != child_parts:
                        continue
                inspected_entries += 1
                if inspected_entries > max_entries:
                    partial = True
                    break
                child = current_path / directory
                try:
                    jail.resolve(jail.relative(child), must_exist=True, expect="directory")
                except (OSError, ValueError, WorkspaceSecurityError):
                    error_files += 1
                    cycle_incomplete = True
                    continue
                safe_directories.append(directory)
            directories[:] = safe_directories
            if partial:
                break
            for filename in sorted(files):
                self._cancel_if_requested(cancel_event)
                candidate = current_path / filename
                try:
                    relative_path = jail.relative(candidate)
                except WorkspaceSecurityError:
                    error_files += 1
                    cycle_incomplete = True
                    continue
                if cursor_key is not None and scan_key(relative_path) <= cursor_key:
                    continue
                inspected_entries += 1
                if inspected_entries > max_entries or time.monotonic() >= deadline:
                    partial = True
                    break
                if not _is_candidate(source, relative_path):
                    next_cursor = relative_path
                    continue
                if scanned_files >= source.max_files:
                    partial = True
                    break
                try:
                    checked = jail.resolve(
                        relative_path, must_exist=True, expect="file"
                    )
                    status = checked.stat()
                except (OSError, ValueError, WorkspaceSecurityError):
                    error_files += 1
                    cycle_incomplete = True
                    next_cursor = relative_path
                    continue
                scanned_files += 1
                seen.add(relative_path)
                preceding_cursor = next_cursor
                next_cursor = relative_path
                size = status.st_size
                mtime_ns = status.st_mtime_ns
                try:
                    file_device, file_inode = _file_identity(status)
                except AgentCatalogError:
                    error_files += 1
                    cycle_incomplete = True
                    continue
                previous = existing.get(relative_path)
                if (
                    previous is not None
                    and previous["status"] in {"ready", "oversized", "scan-oversized", "unsupported", "corrupt"}
                    and previous["error_code"] != "metadata_read_failed"
                    and (previous["status"] != "oversized" or size > source.max_file_bytes)
                    and (previous["status"] != "scan-oversized" or size > source.max_scan_bytes)
                    and previous["size"] == size
                    and previous["mtime_ns"] == mtime_ns
                    and previous["file_device"] == file_device
                    and previous["file_inode"] == file_inode
                    and previous["parser_version"] == AGENT_CATALOG_PARSER_VERSION
                    and previous["source_fingerprint"]
                    == source.binding_fingerprint
                ):
                    if previous["status"] == "ready":
                        unchanged_files += 1
                    elif previous["status"] in {"oversized", "scan-oversized"}:
                        skipped_files += 1
                    else:
                        error_files += 1
                    continue
                if size > source.max_file_bytes:
                    skipped_files += 1
                    updates.append(
                        _IndexedFile(
                            source.source_id,
                            source.provider,
                            source.binding_fingerprint,
                            relative_path,
                            size,
                            mtime_ns,
                            file_device,
                            file_inode,
                            None,
                            "oversized",
                            "file_too_large",
                        )
                    )
                    continue
                if scanned_bytes + size > source.max_scan_bytes:
                    skipped_files += 1
                    updates.append(
                        _IndexedFile(
                            source.source_id,
                            source.provider,
                            source.binding_fingerprint,
                            relative_path,
                            size,
                            mtime_ns,
                            file_device,
                            file_inode,
                            None,
                            "scan-oversized" if size > source.max_scan_bytes else "deferred",
                            "file_exceeds_scan_budget" if size > source.max_scan_bytes else "scan_budget_exceeded",
                        )
                    )
                    if size <= source.max_scan_bytes:
                        # Retry from this file next time, rather than charging
                        # an earlier transient failure the whole budget again.
                        next_cursor = preceding_cursor
                        partial = True
                        break
                    continue
                scanned_bytes += size
                updated_at = _iso_from_epoch(status.st_mtime)
                try:
                    data, truncated = _read_metadata_bytes(checked, size)
                    after_read = checked.stat()
                    if (
                        after_read.st_size != size
                        or after_read.st_mtime_ns != mtime_ns
                    ):
                        raise AgentCatalogError("file_changed_during_metadata_read")
                    fingerprint = hashlib.sha256(
                        data + str(size).encode("ascii")
                    ).hexdigest()
                    parsed = file_reader.parse(
                        relative_path, data, updated_at=updated_at, truncated=truncated
                    )
                    reference = _conversation_ref(
                        source.source_id,
                        source.provider,
                        parsed.native_session_id,
                        relative_path,
                    )
                    updates.append(
                        _IndexedFile(
                            source.source_id,
                            source.provider,
                            source.binding_fingerprint,
                            relative_path,
                            size,
                            mtime_ns,
                            file_device,
                            file_inode,
                            fingerprint,
                            "ready",
                            None,
                            reference,
                            parsed.native_session_id,
                            parsed.title,
                            parsed.cwd,
                            parsed.created_at,
                            parsed.updated_at,
                            parsed.metadata_truncated,
                        )
                    )
                    parsed_files += 1
                except AgentCatalogError as exc:
                    error_files += 1
                    error_code = str(exc)
                    if error_code == "file_changed_during_metadata_read":
                        record_status = "active-writing"
                    elif error_code in {
                        "missing_session_id",
                        "no_metadata_json",
                        "session_id_mismatch",
                    }:
                        record_status = "unsupported"
                    else:
                        record_status = "corrupt"
                    updates.append(
                        _IndexedFile(
                            source.source_id,
                            source.provider,
                            source.binding_fingerprint,
                            relative_path,
                            size,
                            mtime_ns,
                            file_device,
                            file_inode,
                            None,
                            record_status,
                            error_code,
                        )
                    )
                except (OSError, UnicodeError):
                    error_files += 1
                    updates.append(
                        _IndexedFile(
                            source.source_id,
                            source.provider,
                            source.binding_fingerprint,
                            relative_path,
                            size,
                            mtime_ns,
                            file_device,
                            file_inode,
                            None,
                            "corrupt",
                            "metadata_read_failed",
                        )
                    )
            if partial:
                break
        if walk_errors:
            error_files += len(walk_errors)
            partial = True
            cycle_incomplete = True

        scan_complete = not partial
        self._cancel_if_requested(cancel_event)
        counts = {"scanned_files": scanned_files, "parsed_files": parsed_files,
                  "unchanged_files": unchanged_files, "skipped_files": skipped_files,
                  "error_files": error_files, "scanned_bytes": scanned_bytes}
        with self._lock, closing(self._connect()) as connection:
            return store_scan(
                connection, source_id=source.source_id, provider=source.provider,
                parser_version=AGENT_CATALOG_PARSER_VERSION, updates=updates, seen=seen,
                generation=generation, scan_complete=scan_complete,
                cycle_incomplete=cycle_incomplete, next_cursor=next_cursor,
                scan_fingerprint=scan_fingerprint, counts=counts,
                check_cancel=lambda: self._cancel_if_requested(cancel_event))

    def source_summaries(self, policy: AgentSourcePolicy) -> list[dict[str, Any]]:
        refreshes: dict[str, sqlite3.Row] = {}
        status_counts: dict[str, dict[str, int]] = {}
        if self.database_path.exists():
            with self._lock, closing(self._connect()) as connection:
                rows = connection.execute("SELECT * FROM catalog_refreshes").fetchall()
                refreshes = {str(row["source_id"]): row for row in rows}
                count_rows = connection.execute(
                    """
                    SELECT source_id, status, COUNT(*) AS record_count
                    FROM catalog_files
                    GROUP BY source_id, status
                    """
                ).fetchall()
                for row in count_rows:
                    status_counts.setdefault(str(row["source_id"]), {})[
                        str(row["status"])
                    ] = int(row["record_count"])
        results: list[dict[str, Any]] = []
        for source in policy.sources:
            refresh = refreshes.get(source.source_id)
            results.append(
                {
                    **source.as_dict(),
                    "record_status_counts": status_counts.get(
                        source.source_id, {}
                    ),
                    "last_refresh": (
                        None
                        if refresh is None
                        else {
                            "refreshed_at": refresh["refreshed_at"],
                            "partial": bool(refresh["partial"]),
                            "scan_complete": bool(refresh["scan_complete"]),
                            "retryable_files": refresh["retryable_files"],
                            "scanned_files": refresh["scanned_files"],
                            "parsed_files": refresh["parsed_files"],
                            "unchanged_files": refresh["unchanged_files"],
                            "skipped_files": refresh["skipped_files"],
                            "error_files": refresh["error_files"],
                            "removed_files": refresh["removed_files"],
                        }
                    ),
                }
            )
        return results

    def _display_cwd(self, value: str | None) -> str | None:
        if not value:
            return None
        candidate = Path(value)
        if not candidate.is_absolute():
            return None
        try:
            relative = candidate.resolve(strict=False).relative_to(self.workspace_root)
        except (OSError, ValueError):
            return None
        text = relative.as_posix()
        return "." if text == "." else text

    def _record_payload(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "conversation_ref": row["conversation_ref"],
            "provider": row["provider"],
            "native_session_id": row["native_session_id"],
            "title": row["title"],
            "cwd": self._display_cwd(row["cwd"]),
            # Raw recorded path, for server-side authorization only. The
            # service strips this before the record reaches an MCP response.
            "cwd_absolute": row["cwd"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "source_id": row["source_id"],
            "resumable": True,
            "attachable": False,
            "status": row["status"],
            "metadata_truncated": bool(row["metadata_truncated"]),
        }

    @staticmethod
    def _authorize_record(
        policy: AgentSourcePolicy,
        row: sqlite3.Row,
        *,
        require_unchanged_metadata: bool = True,
    ) -> Path:
        source = policy.get(str(row["source_id"]))
        if source.provider != row["provider"]:
            raise PermissionError("Agent conversation provider binding is invalid")
        if source.binding_fingerprint != row["source_fingerprint"]:
            raise PermissionError("Agent conversation source binding is stale")
        checked = source.jail().resolve(
            str(row["relative_path"]), must_exist=True, expect="file"
        )
        status = checked.stat()
        try:
            file_device, file_inode = _file_identity(status)
        except AgentCatalogError as exc:
            raise PermissionError(
                "Agent conversation file identity is unsupported"
            ) from exc
        if file_device != row["file_device"] or file_inode != row["file_inode"]:
            raise PermissionError(
                "Agent conversation file identity changed since the last catalog refresh"
            )
        if require_unchanged_metadata and (
            status.st_size != row["size"]
            or status.st_mtime_ns != row["mtime_ns"]
        ):
            raise PermissionError(
                "Agent conversation file changed since the last catalog refresh"
            )
        return checked

    def list_records(
        self,
        policy: AgentSourcePolicy,
        *,
        provider: str = "",
        source_id: str = "",
        query: str = "",
        cursor: int = 0,
        limit: int = 50,
        max_bytes: int = DEFAULT_CATALOG_OUTPUT_BYTES,
    ) -> dict[str, Any]:
        if (
            isinstance(cursor, bool)
            or not isinstance(cursor, int)
            or not 0 <= cursor <= 1_000_000
        ):
            raise AgentCatalogError("cursor must be between 0 and 1000000")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_CATALOG_RESULTS:
            raise AgentCatalogError(f"limit must be between 1 and {MAX_CATALOG_RESULTS}")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not 1024 <= max_bytes <= MAX_CATALOG_OUTPUT_BYTES
        ):
            raise AgentCatalogError(
                f"max_bytes must be between 1024 and {MAX_CATALOG_OUTPUT_BYTES}"
            )
        if not isinstance(query, str) or len(query) > 200:
            raise AgentCatalogError("query is limited to 200 characters")
        enabled = [source for source in policy.sources if source.enabled]
        if source_id:
            selected = policy.get(source_id)
            enabled = [selected]
        if provider:
            if provider not in CATALOG_PROVIDERS:
                raise AgentCatalogError("provider must be codex, claude-code or agy")
            enabled = [source for source in enabled if source.provider == provider]
        if not enabled or not self.database_path.exists():
            return {
                "conversations": [],
                "count": 0,
                "cursor": cursor,
                "next_cursor": None,
                "bytes_used": 0,
                "max_bytes": max_bytes,
                "required_bytes_for_next_record": None,
                "truncated": False,
                "unavailable_records_skipped": 0,
                "active_writing_records_skipped": 0,
            }
        source_ids = [source.source_id for source in enabled]
        placeholders = ",".join("?" for _ in source_ids)
        parameters: list[Any] = [*source_ids]
        where = [f"source_id IN ({placeholders})", "status = 'ready'"]
        if query:
            where.append(
                "(title LIKE ? ESCAPE '\\' OR native_session_id LIKE ? ESCAPE '\\')"
            )
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.extend((f"%{escaped}%", f"%{escaped}%"))
        parameters.extend((limit + 1, cursor))
        sql = (
            "SELECT * FROM catalog_files WHERE "
            + " AND ".join(where)
            + " ORDER BY updated_at DESC, conversation_ref ASC LIMIT ? OFFSET ?"
        )
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(sql, parameters).fetchall()
        has_more = len(rows) > limit
        selected_payloads: list[dict[str, Any]] = []
        bytes_used = 0
        required_bytes_for_next_record: int | None = None
        next_offset = cursor
        unavailable_records_skipped = 0
        active_writing_records_skipped = 0
        for index, row in enumerate(rows):
            try:
                self._authorize_record(policy, row)
            except PermissionError as exc:
                unavailable_records_skipped += 1
                if "changed since the last catalog refresh" in str(exc):
                    active_writing_records_skipped += 1
                next_offset = cursor + index + 1
                continue
            except (OSError, ValueError, WorkspaceSecurityError):
                unavailable_records_skipped += 1
                next_offset = cursor + index + 1
                continue
            payload = self._record_payload(row)
            size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if bytes_used + size > max_bytes:
                required_bytes_for_next_record = size
                has_more = True
                break
            selected_payloads.append(payload)
            bytes_used += size
            next_offset = cursor + index + 1
            if len(selected_payloads) >= limit:
                break
        return {
            "conversations": selected_payloads,
            "count": len(selected_payloads),
            "cursor": cursor,
            "next_cursor": next_offset if has_more else None,
            "bytes_used": bytes_used,
            "max_bytes": max_bytes,
            "required_bytes_for_next_record": required_bytes_for_next_record,
            "truncated": has_more,
            "unavailable_records_skipped": unavailable_records_skipped,
            "active_writing_records_skipped": active_writing_records_skipped,
        }

    def inspect_record(
        self, policy: AgentSourcePolicy, conversation_ref: str
    ) -> dict[str, Any]:
        row = _ready_row(self, conversation_ref)
        # Revalidate the source root and indexed file on every inspect so a
        # path replacement, deletion, or reparse change invalidates old rows.
        self._authorize_record(policy, row)
        return self._record_payload(row)

    def conversation_mark(self, policy: AgentSourcePolicy, ref: str) -> list[int]:
        """Sample the metadata of an authorized conversation file."""
        row = _ready_row(self, ref)
        checked = self._authorize_record(policy, row, require_unchanged_metadata=False)
        return _file_mark(checked.stat())

    def authorize_attachment(
        self, policy: AgentSourcePolicy, conversation_ref: str
    ) -> dict[str, Any]:
        """Revalidate one catalog binding without requiring an unchanged file size.

        Native agent histories are append-only during normal use.  A bound
        TianCheng session may therefore continue after the same file grows, but
        source/root/file identity and the bounded provider metadata must still
        match the indexed record on every run.
        """

        row = _ready_row(self, conversation_ref)
        checked = self._authorize_record(
            policy, row, require_unchanged_metadata=False
        )
        reader = history_reader(str(row["provider"]))
        if isinstance(reader, SummaryHistory):  # identity from the stat above; never read transcript bytes
            reader.check_attachment(policy.get(str(row["source_id"])).jail(), str(row["native_session_id"]), row["cwd"])
            return {**self._record_payload(row), "file_mark": _file_mark(checked.stat())}
        before = checked.stat()
        data, truncated = _read_metadata_bytes(checked, before.st_size)
        after = checked.stat()
        if (
            before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            raise PermissionError(
                "Agent conversation changed during attachment validation"
            )
        updated_at = _iso_from_epoch(after.st_mtime)
        relative_path = str(row["relative_path"])
        if not isinstance(reader, FileHistory):
            raise PermissionError("Agent conversation provider is unsupported")
        parsed = reader.parse(relative_path, data, updated_at=updated_at, truncated=truncated)
        if parsed.native_session_id != row["native_session_id"]:
            raise PermissionError("Agent conversation native session binding changed")
        if parsed.cwd != row["cwd"]:
            raise PermissionError("Agent conversation working directory binding changed")
        return {**self._record_payload(row), "file_mark": _file_mark(after)}


def _refresh_summaries(
    self: AgentCatalog, source: AgentSource, reader: SummaryHistory, cancel_event: threading.Event | None
) -> dict[str, Any]:
    """Index conversations from a provider summary store; transcript files are only stat'ed."""
    deadline = time.monotonic() + source.max_refresh_seconds

    def check() -> None:
        self._cancel_if_requested(cancel_event)
        if time.monotonic() >= deadline:
            raise TimeoutError("summary refresh budget exhausted")

    def charge(size: int) -> None:
        counts["scanned_bytes"] += size

    self._cancel_if_requested(cancel_event)
    jail = source.jail()
    existing = self._existing(source.source_id)
    counts = dict.fromkeys((*COUNT_KEYS, "scanned_bytes"), 0)
    updates: list[_IndexedFile] = []
    seen: set[str] = set()
    fingerprint = hashlib.sha256(json.dumps([
        reader.scan_fingerprint, source.binding_fingerprint, AGENT_CATALOG_PARSER_VERSION,
        source.as_dict()["limits"]], sort_keys=True).encode()).hexdigest()
    with closing(self._connect()) as connection:
        prior = connection.execute("SELECT * FROM catalog_refreshes WHERE source_id = ?",
                                   (source.source_id,)).fetchone()
    resume = prior and prior["scan_cursor"] and prior["scan_fingerprint"] == fingerprint
    generation = prior["scan_generation"] if resume else uuid.uuid4().hex
    cursor = prior["scan_cursor"] if resume else None
    incomplete = bool(resume and prior["cycle_incomplete"])
    try:
        check()
        summaries, next_cursor = reader.read_summaries(
            jail, source.max_files, cursor, check, source.max_scan_bytes, charge)
        complete = next_cursor is None
    except (OSError, ValueError, WorkspaceSecurityError) as exc:
        summaries, next_cursor, complete = {}, cursor, False
        counts["error_files"] = int(not isinstance(exc, TimeoutError))
    for native_id, cwd in summaries.items():
        self._cancel_if_requested(cancel_event)
        if time.monotonic() >= deadline:
            next_cursor, complete = cursor, False
            break
        cursor = native_id
        relative_path = reader.conversation_path(native_id)
        try:
            status = jail.resolve(relative_path, must_exist=True, expect="file").stat()
            identity = _file_identity(status)
        except FileNotFoundError:
            continue  # summary rows outlive deleted conversations
        except (OSError, ValueError, WorkspaceSecurityError, AgentCatalogError):
            counts["error_files"] += 1  # keeps the old index: no stale removal this round
            continue
        counts["scanned_files"] += 1
        seen.add(relative_path)
        previous = existing.get(relative_path)
        current = (status.st_size, status.st_mtime_ns, *identity, cwd,
                   AGENT_CATALOG_PARSER_VERSION, source.binding_fingerprint, "ready")
        if previous is not None and current == tuple(previous[key] for key in (
                "size", "mtime_ns", "file_device", "file_inode", "cwd",
                "parser_version", "source_fingerprint", "status")):
            counts["unchanged_files"] += 1
            continue
        counts["parsed_files"] += 1
        updates.append(_IndexedFile(
            source.source_id, source.provider, source.binding_fingerprint, relative_path,
            status.st_size, status.st_mtime_ns, *identity, None, "ready", None,
            _conversation_ref(source.source_id, source.provider, native_id, relative_path),
            native_id, reader.title(native_id), cwd, None,
            _iso_from_epoch(status.st_mtime), False))
    self._cancel_if_requested(cancel_event)
    with self._lock, closing(self._connect()) as connection:
        return store_scan(
            connection, source_id=source.source_id, provider=source.provider,
            parser_version=AGENT_CATALOG_PARSER_VERSION, updates=updates, seen=seen,
            generation=generation, scan_complete=complete,
            cycle_incomplete=incomplete or counts["error_files"] > 0, next_cursor=next_cursor,
            scan_fingerprint=fingerprint, counts=counts,
            check_cancel=lambda: self._cancel_if_requested(cancel_event))
