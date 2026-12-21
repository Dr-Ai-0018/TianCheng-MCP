"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any


from .tool_registration import ToolRegistration, READ_ONLY, DESTRUCTIVE


def register_workspace_info(context: ToolRegistration) -> None:
    call = context.call
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description=(
            "Show the fixed workspace, server version, enabled local capabilities, and "
            "every directory the static access policy grants."
        ),
        annotations=READ_ONLY,
    )
    def workspace_info() -> dict[str, Any]:
        return call("workspace_info", ".", service.workspace_info)


def register_job_status(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description=(
            "Return the status of a request that automatically continued as a background job. "
            "This is always a lightweight operation."
        ),
        annotations=READ_ONLY,
    )
    def job_status(job_id: str) -> dict[str, Any]:
        return call_label("job_status", "<job>", lambda: service.job_status(job_id))


    @mcp.tool(
        description=(
            "Return the completed result of a background job, subject to a byte limit. "
            "If it is still running, return ready=false. List-like results support cursor/max_items."
        ),
        annotations=READ_ONLY,
    )
    def job_result(
        job_id: str,
        cursor: int = 0,
        max_items: int = 100,
        max_bytes: int = 262144,
    ) -> dict[str, Any]:
        return call_label(
            "job_result",
            "<job>",
            lambda: service.job_result(
                job_id,
                cursor=cursor,
                max_items=max_items,
                max_bytes=max_bytes,
            ),
        )


    @mcp.tool(
        description="Cancel a queued or running background job and request cleanup of its worker.",
        annotations=DESTRUCTIVE,
    )
    def job_cancel(job_id: str, reason: str = "") -> dict[str, Any]:
        return call_label("job_cancel", "<job>", lambda: service.job_cancel(job_id, reason))


    @mcp.tool(
        description="List retained background jobs without exposing command arguments or file contents.",
        annotations=READ_ONLY,
    )
    def job_list(include_finished: bool = True, limit: int = 50) -> dict[str, Any]:
        return call_label("job_list", "<jobs>", lambda: service.job_list(include_finished, limit))
