"""Codex native history for the catalog.

Codex writes one ``rollout-*.jsonl`` file per session under
``sessions/YYYY/MM/DD/``; its first ``session_meta`` row carries the session
id, working directory and start time.
"""

from __future__ import annotations

from pathlib import PureWindowsPath
import re

from .agent_catalog_metadata import (
    NATIVE_SESSION_ID,
    AgentCatalogError,
    ParsedConversation,
    bounded_metadata_text,
    json_metadata_lines,
    normalize_timestamp,
)

_ROLLOUT = re.compile(r"rollout-.+\.jsonl", re.IGNORECASE)


class CodexHistory:
    def is_candidate(self, path: PureWindowsPath, lowered: list[str]) -> bool:
        if len(path.parts) < 4 or not _ROLLOUT.fullmatch(path.name):
            return False
        year, month, day = path.parts[:3]
        return (
            len(year) == 4
            and len(month) == 2
            and len(day) == 2
            and year.isdigit()
            and month.isdigit()
            and day.isdigit()
        )

    def parse(
        self, relative_path: str, data: bytes, *, updated_at: str, truncated: bool
    ) -> ParsedConversation:
        rows, rows_truncated = json_metadata_lines(data)
        native_id: str | None = None
        cwd: str | None = None
        created_at: str | None = None
        for row in rows:
            timestamp = normalize_timestamp(row.get("timestamp"))
            created_at = created_at or timestamp
            if row.get("type") != "session_meta":
                continue
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            candidate = payload.get("id")
            if isinstance(candidate, str) and NATIVE_SESSION_ID.fullmatch(candidate):
                native_id = candidate
            cwd = bounded_metadata_text(payload.get("cwd"), 2048)
            created_at = normalize_timestamp(payload.get("timestamp")) or created_at
            break
        if native_id is None:
            raise AgentCatalogError("missing_session_id")
        return ParsedConversation(
            native_session_id=native_id,
            title=f"Codex session {native_id[:8]}",
            cwd=cwd,
            created_at=created_at,
            updated_at=updated_at,
            metadata_truncated=truncated or rows_truncated,
        )


HISTORY = CodexHistory()
