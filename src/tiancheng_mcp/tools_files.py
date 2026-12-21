"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any


from .tool_registration import ToolRegistration, _audit_path, READ_ONLY, WRITE_IDEMPOTENT, WRITE, DESTRUCTIVE


def register_list_dir(context: ToolRegistration) -> None:
    call = context.call
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description="List a workspace-relative directory with bounded recursive depth (1-5).",
        annotations=READ_ONLY,
    )
    def list_dir(path: str = ".", depth: int = 1) -> dict[str, Any]:
        return call("list_dir", path, lambda: service.list_dir(path, depth))


    @mcp.tool(
        description="Return basic metadata for one workspace-relative file or directory.",
        annotations=READ_ONLY,
    )
    def stat(path: str) -> dict[str, Any]:
        return call("stat", path, lambda: service.stat(path))


    @mcp.tool(
        description="Return a bounded SHA-256 hash and size for one workspace-relative file.",
        annotations=READ_ONLY,
    )
    def hash_file(path: str, max_bytes: int = 268435456) -> dict[str, Any]:
        return call("hash_file", path, lambda: service.hash_file(path, max_bytes))


    @mcp.tool(
        description=(
            "Read a UTF text file with a byte cap. Optional start_line/end_line are 1-based "
            "and useful for large files; binary content is refused."
        ),
        annotations=READ_ONLY,
    )
    def read_text(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_bytes: int = 262144,
    ) -> dict[str, Any]:
        return call(
            "read_text",
            path,
            lambda: service.read_text(path, start_line, end_line, max_bytes),
        )


    @mcp.tool(
        description=(
            "Read a large UTF text file by source-byte cursor. Continue with the returned "
            "next_offset_bytes; binary content and invalid cursor boundaries are refused."
        ),
        annotations=READ_ONLY,
    )
    def read_text_chunk(
        path: str,
        offset_bytes: int = 0,
        max_bytes: int = 262144,
    ) -> dict[str, Any]:
        return call(
            "read_text_chunk",
            path,
            lambda: service.read_text_chunk(path, offset_bytes, max_bytes),
        )


def register_write_text(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description="Atomically create or replace a UTF-8 text file inside the workspace.",
        annotations=WRITE_IDEMPOTENT,
    )
    def write_text(
        path: str,
        content: str,
        create_parents: bool = True,
        expected_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "write_text",
            path,
            lambda: service.write_text(path, content, create_parents, expected_sha256),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "write_text", [path, content, create_parents, expected_sha256]
            ),
        )


    @mcp.tool(
        description=(
            "Atomically replace exact text only when the match count and optional SHA-256 "
            "precondition agree, preventing ambiguous or stale edits."
        ),
        annotations=WRITE_IDEMPOTENT,
    )
    def edit_text(
        path: str,
        old_text: str,
        new_text: str,
        expected_replacements: int = 1,
        expected_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "edit_text",
            path,
            lambda: service.edit_text(
                path, old_text, new_text, expected_replacements, expected_sha256
            ),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "edit_text", [path, old_text, new_text, expected_replacements, expected_sha256]
            ),
        )


    @mcp.tool(
        description=(
            "Append UTF-8 text to a workspace file, optionally creating parents; an optional "
            "SHA-256 precondition prevents appending to stale content."
        ),
        annotations=WRITE,
    )
    def append_text(
        path: str,
        content: str,
        create_parents: bool = True,
        expected_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "append_text",
            path,
            lambda: service.append_text(path, content, create_parents, expected_sha256),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "append_text", [path, content, create_parents, expected_sha256]
            ),
        )


def register_mkdir(context: ToolRegistration) -> None:
    call = context.call
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description="Create a workspace-relative directory.",
        annotations=WRITE,
    )
    def mkdir(
        path: str,
        parents: bool = True,
        exist_ok: bool = True,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "mkdir", path, lambda: service.mkdir(path, parents, exist_ok),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("mkdir", [path, parents, exist_ok]),
        )


    @mcp.tool(
        description="Move or rename a file/directory inside the workspace; never overwrites.",
        annotations=WRITE,
    )
    def move(source: str, destination: str, idempotency_key: str | None = None) -> dict[str, Any]:
        label = f"{_audit_path(source)} -> {_audit_path(destination)}"
        return call_label(
            "move", label, lambda: service.move(source, destination),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("move", [source, destination]),
        )


    @mcp.tool(
        description="Copy a file/directory inside the workspace; never overwrites.",
        annotations=WRITE,
    )
    def copy(source: str, destination: str, idempotency_key: str | None = None) -> dict[str, Any]:
        label = f"{_audit_path(source)} -> {_audit_path(destination)}"
        return call_label(
            "copy", label, lambda: service.copy(source, destination),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("copy", [source, destination]),
        )


    @mcp.tool(
        description=(
            "Move a file/directory to .tiancheng-trash for recovery. Only "
            "trash_purge permanently removes a trashed item."
        ),
        annotations=DESTRUCTIVE,
    )
    def delete(path: str, idempotency_key: str | None = None) -> dict[str, Any]:
        return call_label(
            "delete", path, lambda: service.delete(path),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("delete", [path]),
        )


    @mcp.tool(
        description="List recoverable items in .tiancheng-trash without reading their contents.",
        annotations=READ_ONLY,
    )
    def trash_list(max_results: int = 200) -> dict[str, Any]:
        return call("trash_list", ".tiancheng-trash", lambda: service.trash_list(max_results))


def register_trash_restore(context: ToolRegistration) -> None:
    call = context.call
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description=(
            "Restore one direct trash item to its recorded original path or an explicit "
            "workspace-relative destination; existing files are never overwritten."
        ),
        annotations=WRITE,
    )
    def trash_restore(
        trash_path: str, destination: str | None = None, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        label = f"{_audit_path(trash_path)} -> {_audit_path(destination)}"
        return call_label(
            "trash_restore", label, lambda: service.trash_restore(trash_path, destination),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "trash_restore", [trash_path, destination]
            ),
        )


    @mcp.tool(
        description=(
            "Permanently purge one direct trash item, or all items when trash_path is omitted. "
            "This cannot be undone and refuses reparse-point trees."
        ),
        annotations=DESTRUCTIVE,
    )
    def trash_purge(
        trash_path: str | None = None, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return call_label(
            "trash_purge",
            trash_path or ".tiancheng-trash",
            lambda: service.trash_purge(trash_path),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint("trash_purge", [trash_path]),
        )


    @mcp.tool(
        description="Find workspace entries with a bounded glob, optionally rooted at base_path.",
        annotations=READ_ONLY,
    )
    def glob(pattern: str, max_results: int = 200, base_path: str = ".") -> dict[str, Any]:
        return call("glob", base_path, lambda: service.glob(pattern, max_results, base_path))


    @mcp.tool(
        description=(
            "Search bounded UTF text files. base_path narrows enumeration before glob_pattern "
            "filtering; results contain relative path, 1-based line number, and short context."
        ),
        annotations=READ_ONLY,
    )
    def search_text(
        query: str,
        glob_pattern: str = "**/*",
        case_sensitive: bool = False,
        max_results: int = 100,
        max_scan_bytes: int = 33554432,
        include_hidden: bool = True,
        respect_gitignore: bool = True,
        include_internal: bool = False,
        timeout_seconds: int = 30,
        base_path: str = ".",
    ) -> dict[str, Any]:
        return call(
            "search_text",
            base_path,
            lambda: service.search_text(
                query,
                glob_pattern,
                case_sensitive,
                max_results,
                max_scan_bytes,
                include_hidden,
                respect_gitignore,
                include_internal,
                timeout_seconds,
                base_path,
            ),
        )
