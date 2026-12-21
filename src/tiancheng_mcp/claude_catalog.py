"""Claude Code native history for the catalog.

Claude Code writes one ``<session-id>.jsonl`` file per session under
``projects/<project>/``; helper directories (subagents, tool results, caches,
...) are not conversations.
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

_SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}\.jsonl", re.IGNORECASE)
_EXCLUDED_PARTS = frozenset(
    {
        "subagents",
        "tool-results",
        "tool-cache",
        "plans",
        "attachments",
        "session-env",
        "shell-snapshots",
        "cache",
        "backup",
        "backups",
        "plugins",
        "hooks",
    }
)


class ClaudeHistory:
    def is_candidate(self, path: PureWindowsPath, lowered: list[str]) -> bool:
        if len(path.parts) < 2 or not _SESSION.fullmatch(path.name):
            return False
        return not any(part in _EXCLUDED_PARTS for part in lowered)

    def parse(
        self, relative_path: str, data: bytes, *, updated_at: str, truncated: bool
    ) -> ParsedConversation:
        rows, rows_truncated = json_metadata_lines(data)
        filename_id = PureWindowsPath(relative_path.replace("/", "\\")).stem
        native_id = filename_id if NATIVE_SESSION_ID.fullmatch(filename_id) else None
        cwd: str | None = None
        created_at: str | None = None
        for row in rows:
            candidate = row.get("sessionId")
            if isinstance(candidate, str) and NATIVE_SESSION_ID.fullmatch(candidate):
                if native_id is not None and candidate != native_id:
                    raise AgentCatalogError("session_id_mismatch")
                native_id = candidate
            cwd = cwd or bounded_metadata_text(row.get("cwd"), 2048)
            created_at = created_at or normalize_timestamp(row.get("timestamp"))
            if native_id and cwd and created_at:
                break
        if native_id is None:
            raise AgentCatalogError("missing_session_id")
        return ParsedConversation(
            native_session_id=native_id,
            title=f"Claude session {native_id[:8]}",
            cwd=cwd,
            created_at=created_at,
            updated_at=updated_at,
            metadata_truncated=truncated or rows_truncated,
        )


HISTORY = ClaudeHistory()
