"""SQLite connection, schema creation and corrupt-file recovery for the agent catalog."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from .agent_catalog_metadata import AgentCatalogError
from .catalog_storage import move_database_group
from .security import FILE_ATTRIBUTE_REPARSE_POINT

AGENT_CATALOG_SCHEMA_VERSION = 3


def connect_catalog(database_path: Path) -> sqlite3.Connection:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(database_path):
        status = database_path.lstat()
        if database_path.is_symlink() or bool(
            getattr(status, "st_file_attributes", 0)
            & FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise AgentCatalogError(
                "Agent catalog database cannot be a symlink or reparse point"
            )
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA journal_mode=WAL")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in {0, 1, 2, AGENT_CATALOG_SCHEMA_VERSION}:
            raise AgentCatalogError("Unsupported agent catalog schema version")
        ensure_schema(connection)
        return connection
    except AgentCatalogError:
        if connection is not None:
            connection.close()
        raise
    except sqlite3.DatabaseError as exc:
        if connection is not None:
            connection.close()
        detail = str(exc).casefold()
        if not any(
            marker in detail
            for marker in ("file is not a database", "database disk image is malformed")
        ):
            raise AgentCatalogError(
                "Agent catalog database is temporarily unavailable"
            ) from exc
        recover_corrupt_database(database_path)
        recovered = sqlite3.connect(database_path, timeout=5)
        recovered.row_factory = sqlite3.Row
        recovered.execute("PRAGMA busy_timeout=5000")
        recovered.execute("PRAGMA journal_mode=WAL")
        ensure_schema(recovered)
        return recovered


def recover_corrupt_database(database_path: Path) -> None:
    if not database_path.exists():
        return
    move_database_group(database_path, "corrupt")


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS catalog_files (
            source_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            file_device INTEGER NOT NULL,
            file_inode INTEGER NOT NULL,
            fingerprint TEXT,
            parser_version INTEGER NOT NULL,
            status TEXT NOT NULL,
            error_code TEXT,
            conversation_ref TEXT,
            native_session_id TEXT,
            title TEXT,
            cwd TEXT,
            created_at TEXT,
            updated_at TEXT,
            metadata_truncated INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (source_id, relative_path)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS catalog_conversation_ref
            ON catalog_files(conversation_ref)
            WHERE conversation_ref IS NOT NULL;
        CREATE INDEX IF NOT EXISTS catalog_source_updated
            ON catalog_files(source_id, updated_at DESC);
        CREATE TABLE IF NOT EXISTS catalog_refreshes (
            source_id TEXT PRIMARY KEY,
            refreshed_at TEXT NOT NULL,
            partial INTEGER NOT NULL,
            scanned_files INTEGER NOT NULL,
            parsed_files INTEGER NOT NULL,
            unchanged_files INTEGER NOT NULL,
            skipped_files INTEGER NOT NULL,
            error_files INTEGER NOT NULL,
            removed_files INTEGER NOT NULL
        );
        """
    )
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(catalog_files)")
    }
    if "file_device" not in columns:
        connection.execute(
            "ALTER TABLE catalog_files ADD COLUMN file_device INTEGER NOT NULL DEFAULT 0"
        )
    if "file_inode" not in columns:
        connection.execute(
            "ALTER TABLE catalog_files ADD COLUMN file_inode INTEGER NOT NULL DEFAULT 0"
        )
    if "scan_generation" not in columns:
        connection.execute("ALTER TABLE catalog_files ADD COLUMN scan_generation TEXT")
    refresh_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(catalog_refreshes)")}
    for name, declaration in (
        ("scan_generation", "TEXT"), ("scan_cursor", "TEXT"),
        ("scan_fingerprint", "TEXT"), ("cycle_incomplete", "INTEGER NOT NULL DEFAULT 0"),
        ("scan_complete", "INTEGER NOT NULL DEFAULT 0"), ("retryable_files", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in refresh_columns:
            connection.execute(f"ALTER TABLE catalog_refreshes ADD COLUMN {name} {declaration}")
    connection.execute(
        f"PRAGMA user_version = {AGENT_CATALOG_SCHEMA_VERSION}"
    )
    connection.commit()
