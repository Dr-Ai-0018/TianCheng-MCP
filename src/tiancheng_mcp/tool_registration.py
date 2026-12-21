"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
from pathlib import PureWindowsPath
from typing import Any, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations, CallToolResult, TextContent

from .jobs import JobCancelled
from .service import TianChengService


_T = TypeVar("_T")


def _exception_group_message(group: BaseExceptionGroup) -> str:
    """Flatten worker/anyio exception groups into a bounded tool error.

    Exception groups must not escape a tool handler: the MCP SDK may otherwise
    terminate the stdio dispatcher instead of returning a JSON-RPC error.
    Keep the response short and never include traceback or operation payloads.
    """

    leaves: list[BaseException] = []

    def collect(exc: BaseException) -> None:
        if isinstance(exc, BaseExceptionGroup):
            for child in exc.exceptions:
                collect(child)
        else:
            leaves.append(exc)

    collect(group)
    if not leaves:
        return "Background operation failed (exception group)"
    first = leaves[0]
    if isinstance(first, JobCancelled):
        return "Job cancelled"
    detail = str(first).strip()
    if detail:
        detail = detail[:500]
        return f"Background operation failed: {detail}"
    return f"Background operation failed: {type(first).__name__}"


READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


WRITE_IDEMPOTENT = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)


DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


EXECUTION = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


OPEN_WORLD_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)


OPEN_WORLD_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


def _audit_path(value: str | None) -> str | None:
    """Return only a relative, non-secret label suitable for an audit log."""

    if value is None or value == "":
        return "."
    candidate = PureWindowsPath(value.replace("/", "\\"))
    if candidate.drive or candidate.root or any(part == ".." for part in candidate.parts):
        return "<rejected-path>"
    return "/".join(part for part in candidate.parts if part != ".") or "."


def _instructions(service: TianChengService) -> str:
    """Describe the path rules that actually apply to this server.

    The two tool families take paths in different shapes, so a single static
    sentence is wrong for one of them.  Stating only the workspace rule is what
    sends a caller to ``read_text`` with an absolute path, where it gets a
    refusal that reads like the grant is broken rather than like the wrong tool.
    """

    paragraphs = [
        "Workspace tools take paths relative to the fixed workspace. For them, "
        "absolute paths, parent traversal, symlinks, junctions, and reparse "
        "points are refused."
    ]
    if service.external_grants.enabled:
        paragraphs.append(
            "The external_* tools take absolute paths outside the workspace. "
            "Without grant_id, the path must be covered by a no-approval static "
            "access policy rule. With a grant_id from external_access_request, an "
            "absolute path must stay within "
            "that grant's root; a path relative to the grant root also works, and "
            "the default '.' means the grant root. Parent traversal, symlinks, "
            "junctions, and reparse points are refused. Call "
            "access_policy_explain to see whether "
            "a path is covered before reading it, and workspace_info to list "
            "every granted directory. Git tools are workspace-only; for a "
            "repository outside the workspace use external_run_command with "
            "command \"git\"."
        )
    paragraphs.append(
        "Delete moves items to .tiancheng-trash instead of permanently "
        "destroying them. Tools that run longer than the interactive budget "
        "automatically return a job_id; use job_status, job_result, and "
        "job_cancel to continue or stop them. Image jobs require media_result "
        "to return pixels; job_result contains only their result handle."
    )
    return " ".join(paragraphs)


class ToolRegistration:
    """Shared auditing, error conversion and feature-gated decorators."""

    expected_errors = (
        FileNotFoundError,
        FileExistsError,
        IsADirectoryError,
        NotADirectoryError,
        PermissionError,
        TimeoutError,
        JobCancelled,
        RuntimeError,
        OSError,
        ValueError,
    )


    def __init__(self, mcp: MCPServer, service: TianChengService):
        self.mcp = mcp
        self.service = service

    def call_label(self,
        tool: str,
        label: str | None,
        operation: Callable[[], _T],
        *,
        job_metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        idempotency_fingerprint: str | None = None,
    ) -> _T | dict[str, Any]:
        try:
            return self.service.run_with_fallback(
                tool,
                label,
                operation,
                metadata=job_metadata,
                idempotency_key=idempotency_key,
                idempotency_fingerprint=idempotency_fingerprint,
            )
        except self.expected_errors as exc:
            raise ToolError(str(exc)) from exc
        except BaseExceptionGroup as exc:
            # A worker can surface an anyio/TaskGroup ExceptionGroup after a
            # cancellation or subprocess failure.  Convert it to a normal
            # protocol-level tool error so one bad call cannot kill stdio.
            raise ToolError(_exception_group_message(exc)) from exc


    def call(self, tool: str, path: str | None, operation: Callable[[], _T]) -> _T:
        return self.call_label(tool, _audit_path(path), operation)


    def native_media(self, payload: dict[str, Any]) -> CallToolResult:
        if 'media_id' in payload:
            return self.service.media.response(payload['media_id'])
        if 'artifact_id' in payload:
            return self.service.artifacts.response(payload['artifact_id'])
        return CallToolResult(content=[TextContent(text='Media processing continues in a background job; use media_result.')],
                              structured_content=payload)


    def media_tool(self, *, feature: str, external: bool = False, **kwargs):
        enabled = getattr(self.service.media_settings, feature) and (not external or self.service.external_grants.enabled)
        return self.mcp.tool(**kwargs) if enabled else lambda fn: fn


    def external_tool(self, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Only expose external-capability tools under the explicit feature flag."""
        if self.service.external_grants.enabled:
            return self.mcp.tool(**kwargs)
        return lambda function: function


    def external_call(self,
        tool: str,
        grant_id: str,
        operation: Callable[[], _T],
        *,
        idempotency_key: str | None = None,
        fingerprint_payload: Any = None,
    ) -> _T | dict[str, Any]:
        return self.call_label(
            tool,
            "<external-grant>",
            operation,
            job_metadata={"grant_id": grant_id},
            idempotency_key=idempotency_key,
            idempotency_fingerprint=(
                self.side_effect_fingerprint(tool, fingerprint_payload)
                if idempotency_key is not None
                else None
            ),
        )


    def side_effect_fingerprint(self, tool: str, payload: Any) -> str:
        """Hash operation inputs without logging or persisting their contents."""

        encoded = json.dumps(
            {"tool": tool, "payload": payload},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
