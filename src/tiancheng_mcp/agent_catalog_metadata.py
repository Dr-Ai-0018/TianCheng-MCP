"""Provider-neutral pieces of the agent history catalog.

Bounded metadata reads, JSON-lines decoding, file identity, timestamps and the
record types every provider's history parser produces. Nothing here knows how
any one provider lays out its history.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
from typing import Any, Callable, Protocol, runtime_checkable


MAX_METADATA_READ_BYTES = 256 * 1024
MAX_METADATA_LINES = 1_000
MAX_METADATA_LINE_BYTES = 64 * 1024
NATIVE_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SIGNED_INT64_MAX = (1 << 63) - 1
_UNSIGNED_INT64_MAX = (1 << 64) - 1


class AgentCatalogError(ValueError):
    """Raised for bounded catalog configuration or query errors."""


def _sqlite_file_identity(value: int) -> int:
    """Encode an unsigned Windows file identity losslessly in SQLite int64."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AgentCatalogError("unsupported_file_identity")
    if value <= _SIGNED_INT64_MAX:
        return value
    if value <= _UNSIGNED_INT64_MAX:
        return value - (1 << 64)
    raise AgentCatalogError("unsupported_file_identity")


def _file_identity(status: os.stat_result) -> tuple[int, int]:
    return (
        _sqlite_file_identity(status.st_dev),
        _sqlite_file_identity(status.st_ino),
    )


@dataclass(frozen=True)
class ParsedConversation:
    native_session_id: str
    title: str
    cwd: str | None
    created_at: str | None
    updated_at: str
    metadata_truncated: bool


@dataclass(frozen=True)
class _IndexedFile:
    source_id: str
    provider: str
    source_fingerprint: str
    relative_path: str
    size: int
    mtime_ns: int
    file_device: int
    file_inode: int
    fingerprint: str | None
    status: str
    error_code: str | None
    conversation_ref: str | None = None
    native_session_id: str | None = None
    title: str | None = None
    cwd: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    metadata_truncated: bool = False


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def normalize_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        return None
    candidate = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def bounded_metadata_text(value: object, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > maximum:
        text = encoded[:maximum].decode("utf-8", errors="ignore")
    return text


def _conversation_ref(
    source_id: str, provider: str, native_session_id: str, relative_path: str
) -> str:
    payload = "\x00".join(
        (
            source_id,
            provider,
            native_session_id,
            relative_path.casefold() if os.name == "nt" else relative_path,
        )
    ).encode("utf-8")
    return "convref_" + hashlib.sha256(payload).hexdigest()[:32]


def _read_metadata_bytes(path: Path, size: int) -> tuple[bytes, bool]:
    maximum = min(size, MAX_METADATA_READ_BYTES)
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    truncated = size > MAX_METADATA_READ_BYTES or len(data) > maximum
    return data[:maximum], truncated


def json_metadata_lines(data: bytes) -> tuple[list[dict[str, Any]], bool]:
    try:
        text = data.decode("utf-8-sig", errors="strict")
    except UnicodeError as exc:
        raise AgentCatalogError("invalid_utf8") from exc
    rows: list[dict[str, Any]] = []
    truncated = False
    for index, line in enumerate(text.splitlines()):
        if index >= MAX_METADATA_LINES:
            truncated = True
            break
        encoded = line.encode("utf-8")
        if len(encoded) > MAX_METADATA_LINE_BYTES:
            truncated = True
            continue
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    if not rows:
        raise AgentCatalogError("no_metadata_json")
    return rows, truncated


@runtime_checkable
class FileHistory(Protocol):
    """History kept as one JSON-lines file per conversation under the source root."""

    def is_candidate(self, path: PureWindowsPath, lowered: list[str]) -> bool:
        """Whether a relative path (and its casefolded parts) is a conversation file."""
        ...

    def parse(
        self, relative_path: str, data: bytes, *, updated_at: str, truncated: bool
    ) -> ParsedConversation:
        """Bounded metadata from the file's head; AgentCatalogError if unusable."""
        ...


@runtime_checkable
class SummaryHistory(Protocol):
    """History indexed from a provider summary store; transcripts are only stat'ed."""

    scan_fingerprint: str

    def read_summaries(self, jail: Any, limit: int, cursor: str | None,
                       check: Callable[[], None], budget: int, charge: Callable[[int], None]
                       ) -> tuple[dict[str, str | None], str | None]:
        """Metadata and a stable continuation key, or None at the end."""
        ...

    def conversation_path(self, native_id: str) -> str: ...

    def title(self, native_id: str) -> str: ...

    def check_attachment(self, jail: Any, native_id: str, recorded_cwd: str | None) -> None:
        """Raise unless the conversation still binds to the recorded cwd."""
        ...
