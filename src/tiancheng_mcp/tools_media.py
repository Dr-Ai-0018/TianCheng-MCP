"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import CallToolResult
from pydantic import StrictFloat, StrictInt

from .attachment_io import FileReference


from .tool_registration import ToolRegistration, _audit_path, READ_ONLY, OPEN_WORLD_WRITE


def register_read_image(context: ToolRegistration) -> None:
    call = context.call
    expected_errors = context.expected_errors
    mcp = context.mcp
    media_tool = context.media_tool
    native_media = context.native_media
    service = context.service
    @media_tool(feature='images', description="Read a static PNG/JPEG/WebP relative to the workspace as native image content. Omitted budgets use deployment defaults (built-in: 30 seconds, 32 MiB source, 1600 px preview, 4 MiB original). Positive per-call overrides must fit deployment maxima; max_edge is preview-only and max_output_bytes is not used by metadata. For background jobs use media_result, not job_result.", annotations=READ_ONLY)
    def read_image(path: str, mode: Literal['preview', 'original', 'metadata'] = 'preview',
                   timeout_seconds: StrictFloat | None = None, max_source_bytes: StrictInt | None = None,
                   max_pixels: StrictInt | None = None, max_output_bytes: StrictInt | None = None,
                   max_edge: StrictInt | None = None) -> CallToolResult:
        try:
            return native_media(call('read_image', path, lambda: service.read_image(path, mode,
                timeout_seconds=timeout_seconds, max_source_bytes=max_source_bytes, max_pixels=max_pixels,
                max_output_bytes=max_output_bytes, max_edge=max_edge)))
        except expected_errors as exc:
            raise ToolError(str(exc)) from exc


    @mcp.tool(description="Retrieve a completed image or export job as native MCP content. Read authorization, source hash and 15-minute result expiry are checked again. Pending jobs return status only.", annotations=READ_ONLY)
    def media_result(job_id: str) -> CallToolResult:
        try:
            return service.audited('media_result', None, lambda: service.media_result(job_id))
        except expected_errors as exc:
            raise ToolError(str(exc)) from exc


    @media_tool(feature='exports', description="Export original workspace file bytes through a temporary opaque resource link (up to 4 MiB, expires after 15 minutes). No conversion or extraction. Client download support is experimental; a prepared link does not prove a user download. Background jobs use media_result.", annotations=READ_ONLY)
    def export_file(path: str) -> CallToolResult:
        try:
            return native_media(call('export_file', path, lambda: service.export_file(path)))
        except expected_errors as exc:
            raise ToolError(str(exc)) from exc


def register_exported_resource(context: ToolRegistration) -> None:
    expected_errors = context.expected_errors
    mcp = context.mcp
    service = context.service
    if service.media_settings.exports:
        @mcp.resource('tiancheng-artifact://file/{artifact_id}', mime_type='application/octet-stream',
                      description='Temporary original binary export; current read authority and source hash required.')
        def exported_resource(artifact_id: str) -> bytes:
            try:
                return service.audited('read_exported_resource', '<artifact>',
                    lambda: service.artifacts.read(artifact_id))
            except expected_errors as exc:
                raise ResourceError(str(exc)) from exc


def register_import_attachment(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    if service.media_settings.attachment_mode != 'off':
        @mcp.tool(description="Import a chat attachment FileRef into the workspace without overwriting. Experimental and locally enabled only. Downloads from locally allowed HTTPS hosts using the locally selected direct or Clash proxy mode, up to 32 MiB; never executes or extracts files. destination is relative with an existing parent, or omitted for a random root .bin file. Reuse the same idempotency_key for retries; background results use job_result.",
                  annotations=OPEN_WORLD_WRITE, meta={'openai/fileParams': ['file']})
        def import_attachment(file: FileReference, idempotency_key: str,
                              destination: str | None = None, expected_sha256: str | None = None,
                              expected_size_bytes: StrictInt | None = None) -> dict[str, Any]:
            return call_label('import_attachment', _audit_path(destination),
                lambda: service.import_attachment(file, destination, expected_sha256=expected_sha256,
                                                  expected_size_bytes=expected_size_bytes),
                idempotency_key=idempotency_key,
                idempotency_fingerprint=side_effect_fingerprint('import_attachment',
                    [file.get('file_id'), destination, expected_sha256.lower() if expected_sha256 else None,
                     expected_size_bytes]))
