"""Pi native history for the catalog.

Pi writes one ``<timestamp>_<uuid>.jsonl`` file per conversation under
``sessions/<encoded cwd>/``. The first line is the session header
(``type: session`` with ``id``, ``timestamp`` and ``cwd``); a forked
conversation's header also names its parent file, which is never read here.
"""

from __future__ import annotations

from pathlib import PureWindowsPath
import re

from .agent_catalog_metadata import (
    AgentCatalogError,
    ParsedConversation,
    bounded_metadata_text,
    json_metadata_lines,
    normalize_timestamp,
)

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_SESSION_FILE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-\d{3}Z_(" + _UUID + r")\.jsonl")
_SESSION_ID = re.compile(_UUID + r"\Z")


class PiHistory:
    def is_candidate(self, path: PureWindowsPath, lowered: list[str]) -> bool:
        return len(path.parts) == 2 and _SESSION_FILE.fullmatch(path.name) is not None

    def parse(
        self, relative_path: str, data: bytes, *, updated_at: str, truncated: bool
    ) -> ParsedConversation:
        rows, rows_truncated = json_metadata_lines(data)
        match = _SESSION_FILE.fullmatch(PureWindowsPath(relative_path.replace("/", "\\")).name)
        if match is None:
            raise AgentCatalogError("unexpected_session_file")
        header = rows[0]
        native_id = header.get("id")
        if header.get("type") != "session" or not isinstance(native_id, str) \
                or not _SESSION_ID.match(native_id):
            raise AgentCatalogError("missing_session_header")
        if native_id != match.group(1):
            raise AgentCatalogError("session_id_mismatch")
        name: str | None = None
        for row in rows[1:]:
            if row.get("type") == "session_info":
                # A later entry without a name clears it.
                name = bounded_metadata_text(row.get("name"), 200)
        return ParsedConversation(
            native_session_id=native_id,
            title=name or f"Pi session {native_id[:8]}",
            cwd=bounded_metadata_text(header.get("cwd"), 2048),
            created_at=normalize_timestamp(header.get("timestamp")),
            updated_at=updated_at,
            metadata_truncated=truncated or rows_truncated,
        )


HISTORY = PiHistory()
