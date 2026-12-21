"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from pydantic import StrictFloat, StrictInt


from .tool_registration import ToolRegistration, READ_ONLY, WRITE_IDEMPOTENT, WRITE, DESTRUCTIVE


def register_external_export_file(context: ToolRegistration) -> None:
    call_label = context.call_label
    expected_errors = context.expected_errors
    media_tool = context.media_tool
    native_media = context.native_media
    service = context.service
    @media_tool(feature='exports', external=True, description="Export original external file bytes with current read authorization. Supply a policy-covered absolute path or a read grant_id. Temporary links recheck authorization and source hash on every read; client download support is experimental.", annotations=READ_ONLY)
    def external_export_file(path: str, grant_id: str | None = None) -> CallToolResult:
        try:
            return native_media(call_label('external_export_file', '<external-media>',
                lambda: service.export_file(path, external=True, grant_id=grant_id),
                job_metadata={'grant_id': grant_id} if grant_id else None))
        except expected_errors as exc:
            raise ToolError(str(exc)) from exc


def register_external_read_image(context: ToolRegistration) -> None:
    call_label = context.call_label
    expected_errors = context.expected_errors
    media_tool = context.media_tool
    native_media = context.native_media
    service = context.service
    @media_tool(feature='images', external=True, description="Read a static PNG/JPEG/WebP outside the workspace as native image content. Use an absolute path covered by external read policy, or a valid read grant_id. Relative paths with a grant are relative to its root. For background jobs retrieve pixels through media_result.", annotations=READ_ONLY)
    def external_read_image(path: str, mode: Literal['preview', 'original', 'metadata'] = 'preview',
                            grant_id: str | None = None, timeout_seconds: StrictFloat | None = None,
                            max_source_bytes: StrictInt | None = None, max_pixels: StrictInt | None = None,
                            max_output_bytes: StrictInt | None = None, max_edge: StrictInt | None = None) -> CallToolResult:
        try:
            result = call_label('external_read_image', '<external-media>',
                                lambda: service.read_image(path, mode, external=True, grant_id=grant_id,
                                    timeout_seconds=timeout_seconds, max_source_bytes=max_source_bytes,
                                    max_pixels=max_pixels, max_output_bytes=max_output_bytes, max_edge=max_edge),
                                job_metadata={'grant_id': grant_id} if grant_id else None)
            return native_media(result)
        except expected_errors as exc:
            raise ToolError(str(exc)) from exc


def register_external_list_dir(context: ToolRegistration) -> None:
    call_label = context.call_label
    external_call = context.external_call
    external_tool = context.external_tool
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @external_tool(
        description="List a directory: with grant_id use an absolute path within its root or a grant-relative path (default '.' is the root); without grant_id supply an absolute path covered by a no-approval static policy rule.",
        annotations=READ_ONLY,
    )
    def external_list_dir(path: str = ".", depth: int = 1, grant_id: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_list_dir", grant_id, lambda: service.external_list_dir(grant_id, path, depth))
        return call_label("external_list_dir", "<external-policy>", lambda: service.policy_external_list_dir(path, depth))


    @external_tool(description="Return metadata: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval static policy rule.", annotations=READ_ONLY)
    def external_stat(path: str, grant_id: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_stat", grant_id, lambda: service.external_stat(grant_id, path))
        return call_label("external_stat", "<external-policy>", lambda: service.policy_external_stat(path))


    @external_tool(description="Read UTF-8 text: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval static policy rule.", annotations=READ_ONLY)
    def external_read_text(path: str, start_line: int | None = None, end_line: int | None = None, max_bytes: int = 262144, grant_id: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_read_text", grant_id, lambda: service.external_read_text(grant_id, path, start_line, end_line, max_bytes))
        return call_label("external_read_text", "<external-policy>", lambda: service.policy_external_read_text(path, start_line, end_line, max_bytes))


    @external_tool(description="Read a source-byte chunk: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval static policy rule.", annotations=READ_ONLY)
    def external_read_text_chunk(path: str, offset_bytes: int = 0, max_bytes: int = 262144, grant_id: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_read_text_chunk", grant_id, lambda: service.external_read_text_chunk(grant_id, path, offset_bytes, max_bytes))
        return call_label("external_read_text_chunk", "<external-policy>", lambda: service.policy_external_read_text_chunk(path, offset_bytes, max_bytes))


    @external_tool(description="Create or replace UTF-8 text: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval writable static policy rule.", annotations=WRITE_IDEMPOTENT)
    def external_write_text(path: str, content: str, create_parents: bool = True, expected_sha256: str | None = None, grant_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_write_text", grant_id, lambda: service.external_write_text(grant_id, path, content, create_parents, expected_sha256), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, path, content, create_parents, expected_sha256])
        return call_label("external_write_text", "<external-policy>", lambda: service.policy_external_write_text(path, content, create_parents, expected_sha256), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_write_text", [path, content, create_parents, expected_sha256]))


    @external_tool(description="Append UTF-8 text: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval writable static policy rule.", annotations=WRITE)
    def external_append_text(path: str, content: str, create_parents: bool = True, expected_sha256: str | None = None, grant_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_append_text", grant_id, lambda: service.external_append_text(grant_id, path, content, create_parents, expected_sha256), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, path, content, create_parents, expected_sha256])
        return call_label("external_append_text", "<external-policy>", lambda: service.policy_external_append_text(path, content, create_parents, expected_sha256), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_append_text", [path, content, create_parents, expected_sha256]))


    @external_tool(description="Create a directory: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval writable static policy rule. exist_ok=False makes repeated calls fail.", annotations=WRITE)
    def external_mkdir(path: str, parents: bool = True, exist_ok: bool = True, grant_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_mkdir", grant_id, lambda: service.external_mkdir(grant_id, path, parents, exist_ok), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, path, parents, exist_ok])
        return call_label("external_mkdir", "<external-policy>", lambda: service.policy_external_mkdir(path, parents, exist_ok), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_mkdir", [path, parents, exist_ok]))


    @external_tool(description="Move or rename: with grant_id use absolute paths within its root or grant-relative paths; without grant_id supply absolute paths covered by one no-approval writable static policy rule. Never overwrites.", annotations=WRITE)
    def external_move(source: str, destination: str, grant_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_move", grant_id, lambda: service.external_move(grant_id, source, destination), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, source, destination])
        return call_label("external_move", "<external-policy>", lambda: service.policy_external_move(source, destination), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_move", [source, destination]))


    @external_tool(description="Copy: with grant_id use absolute paths within its root or grant-relative paths; without grant_id supply absolute paths covered by one no-approval writable static policy rule. Never overwrites.", annotations=WRITE)
    def external_copy(source: str, destination: str, grant_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_copy", grant_id, lambda: service.external_copy(grant_id, source, destination), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, source, destination])
        return call_label("external_copy", "<external-policy>", lambda: service.policy_external_copy(source, destination), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_copy", [source, destination]))


    @external_tool(description="Move an item to trash: with grant_id use an absolute path within its root or a grant-relative path; without grant_id supply an absolute path covered by a no-approval writable static policy rule.", annotations=DESTRUCTIVE)
    def external_delete(path: str, grant_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        if grant_id:
            return external_call("external_delete", grant_id, lambda: service.external_delete(grant_id, path), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, path])
        return call_label("external_delete", "<external-policy>", lambda: service.policy_external_delete(path), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_delete", [path]))


    @external_tool(description="Find paths: with grant_id use an absolute base_path within its root or a grant-relative base_path (default '.' is the root); without grant_id supply an absolute base_path covered by a no-approval static policy rule.", annotations=READ_ONLY)
    def external_glob(
        pattern: str, max_results: int = 200, base_path: str = ".", grant_id: str | None = None
    ) -> dict[str, Any]:
        if grant_id:
            return external_call("external_glob", grant_id, lambda: service.external_glob(grant_id, pattern, max_results, base_path))
        return call_label("external_glob", "<external-policy>", lambda: service.policy_external_glob(pattern, max_results, base_path))


def register_external_search_text(context: ToolRegistration) -> None:
    call_label = context.call_label
    external_call = context.external_call
    external_tool = context.external_tool
    service = context.service
    @external_tool(description="Search text: with grant_id use an absolute base_path within its root or a grant-relative base_path (default '.' is the root); without grant_id supply an absolute base_path covered by a no-approval static policy rule. Defaults scan ignored and internal files; with ripgrep, respect_gitignore=True or include_internal=False narrows results. The Python fallback cannot honor those filters.", annotations=READ_ONLY)
    def external_search_text(
        query: str,
        glob_pattern: str = "**/*",
        case_sensitive: bool = False,
        max_results: int = 100,
        max_scan_bytes: int = 32 * 1024 * 1024,
        include_hidden: bool = True,
        timeout_seconds: int = 30,
        base_path: str = ".",
        grant_id: str | None = None,
        respect_gitignore: bool = False,
        include_internal: bool = True,
    ) -> dict[str, Any]:
        if grant_id:
            return external_call("external_search_text", grant_id, lambda: service.external_search_text(grant_id, query, glob_pattern, case_sensitive, max_results, max_scan_bytes, include_hidden, timeout_seconds, base_path, respect_gitignore, include_internal))
        return call_label("external_search_text", "<external-policy>", lambda: service.policy_external_search_text(query, glob_pattern, case_sensitive, max_results, max_scan_bytes, include_hidden, timeout_seconds, base_path, respect_gitignore, include_internal))
