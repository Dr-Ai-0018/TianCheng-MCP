"""Metadata-only view of agy (Antigravity CLI) conversations for the catalog.

agy keeps one SQLite file per conversation under ``conversations/`` and a
shared ``conversation_summaries.db``.  The catalog never opens the per-
conversation files (they hold the transcript); it only stats them for
identity, and reads the conversation id and workspace from the summary table.
Title, preview and raw summary columns are never selected.

The summary store is read from a private copy (main file plus WAL), so opening
it never creates ``-wal``/``-shm`` files in agy's own directory.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Callable, Iterator
from urllib.parse import urlparse
from urllib.request import url2pathname

SUMMARIES = "conversation_summaries.db"
_CONVERSATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_MAX_CWD_CHARS = 2048
_MAX_WORKSPACE_JSON = 16 * 1024


class AgySummaryError(OSError):
    """The summary store could not be read; the refresh stays incomplete."""


def native_root() -> Path:
    """Where agy itself keeps conversations; ``--conversation`` resumes from here only."""

    return Path.home() / ".gemini" / "antigravity-cli"


def conversation_path(conversation_id: str) -> str:
    return f"conversations/{conversation_id}.db"


def workspace_cwd(raw: object) -> str | None:
    """First ``file://`` workspace URI as a native path, or None."""

    if not isinstance(raw, str) or len(raw) > _MAX_WORKSPACE_JSON:
        return None
    try:
        uris = json.loads(raw)
    except json.JSONDecodeError:
        return None
    for uri in uris if isinstance(uris, list) else []:
        if not isinstance(uri, str):
            continue
        parsed = urlparse(uri)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            continue
        path = url2pathname(parsed.path)  # decodes percent escapes exactly once
        if (path and "\x00" not in path and len(path) <= _MAX_CWD_CHARS
                and os.path.isabs(path) and not path.startswith(("\\\\", "//"))):
            return path
    return None


@contextmanager
def _snapshot(jail, check: Callable[[], None] = lambda: None, budget: int | None = None,
              charge: Callable[[int], None] = lambda size: None) -> Iterator[sqlite3.Connection]:
    """Open a private copy of the summary store; every copied file is resolved through the jail."""

    with tempfile.TemporaryDirectory(prefix="tc-agy-") as private:
        for suffix in ("", "-wal"):
            name = SUMMARIES + suffix
            if suffix and not os.path.lexists(jail.root / name):
                continue
            check()
            source = jail.resolve(name, must_exist=True, expect="file")
            with source.open("rb") as src, Path(private, name).open("wb") as dst:
                remaining = os.fstat(src.fileno()).st_size
                if budget is not None:
                    if remaining > budget:
                        raise AgySummaryError("summary snapshot exceeds scan budget")
                    budget -= remaining
                while remaining:
                    check()
                    chunk = src.read(min(remaining, 256 * 1024))
                    if not chunk:
                        raise AgySummaryError("summary snapshot changed during copy")
                    charge(len(chunk))
                    dst.write(chunk)
                    remaining -= len(chunk)
        check()
        with closing(sqlite3.connect(Path(private, SUMMARIES), timeout=2)) as connection:
            yield connection


def read_summaries(jail, limit: int, cursor: str | None, check: Callable[[], None],
                   budget: int, charge: Callable[[int], None]) -> tuple[dict[str, str | None], str | None]:
    """Page by immutable ID so edits between refreshes cannot reorder the scan."""
    interrupted = None

    def progress() -> int:
        nonlocal interrupted
        try:
            check()
        except Exception as exc:
            interrupted = exc
            return 1
        return 0

    summaries: dict[str, str | None] = {}
    try:
        with _snapshot(jail, check, budget, charge) as connection:
            connection.set_progress_handler(progress, 1000)
            rows = connection.execute(
                "SELECT conversation_id, CASE WHEN length(workspace_uris) <= ? THEN workspace_uris END "
                "FROM conversation_summaries WHERE conversation_id > ? ORDER BY conversation_id",
                (_MAX_WORKSPACE_JSON, cursor or ""))
            with closing(rows):
                for conversation_id, workspace_uris in rows:
                    check()
                    if not isinstance(conversation_id, str) or not _CONVERSATION_ID.fullmatch(conversation_id):
                        continue
                    if len(summaries) == limit:
                        return summaries, next(reversed(summaries))
                    summaries[conversation_id] = workspace_cwd(workspace_uris)
    except sqlite3.Error as exc:
        if interrupted is not None:
            raise interrupted from exc
        raise AgySummaryError("agy summary store is unreadable") from exc
    return summaries, None


def read_summary(jail, conversation_id: str) -> str | None:
    """Current cwd of one conversation; raises when its summary row is gone."""

    try:
        with _snapshot(jail) as connection:
            row = connection.execute(
                "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,)).fetchone()
    except sqlite3.Error as exc:
        raise AgySummaryError("agy summary store is unreadable") from exc
    if row is None:
        raise AgySummaryError("agy conversation summary is gone")
    return workspace_cwd(row[0])


def check_attachment(jail, conversation_id: str, recorded_cwd: str | None) -> None:
    """Attach-time recheck: the source is agy's own store, and its summary row still names the indexed cwd."""

    if os.path.normcase(str(jail.root)) != os.path.normcase(str(native_root().resolve())):
        raise PermissionError("Agent conversation source is not agy's own conversation store")
    try:
        cwd = read_summary(jail, conversation_id)
    except (OSError, ValueError) as exc:  # WorkspaceSecurityError is a ValueError
        raise PermissionError("Agent conversation summary is unavailable") from exc
    if cwd != recorded_cwd:
        raise PermissionError("Agent conversation working directory binding changed")


class AgyHistory:
    """The catalog's view of agy: summary rows, transcripts only stat'ed."""

    scan_fingerprint = "agy-summaries"

    read_summaries = staticmethod(read_summaries)

    def conversation_path(self, native_id: str) -> str:
        return conversation_path(native_id)

    def title(self, native_id: str) -> str:
        return f"agy session {native_id[:8]}"

    def check_attachment(self, jail, native_id: str, recorded_cwd: str | None) -> None:
        check_attachment(jail, native_id, recorded_cwd)


HISTORY = AgyHistory()
