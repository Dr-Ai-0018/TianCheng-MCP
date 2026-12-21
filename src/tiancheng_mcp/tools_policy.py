"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any


from .tool_registration import ToolRegistration, READ_ONLY, WRITE_IDEMPOTENT, WRITE


def register_access_policy_explain(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description="Explain which static access-policy rule matches an absolute path and operation.",
        annotations=READ_ONLY,
    )
    def access_policy_explain(path: str, operation: str = "read") -> dict[str, Any]:
        return call_label(
            "access_policy_explain",
            path,
            lambda: service.access_policy_explain(path, operation),
        )


    @mcp.tool(
        description="Reload a policy file changed locally (for example through tc policy), including in cold-reload mode. This updates the active in-memory snapshot without editing the file or approving a new access request; an invalid file leaves the current policy active.",
        annotations=WRITE,
    )
    def access_policy_reload() -> dict[str, Any]:
        return call_label("access_policy_reload", "<access-policy>", service.reload_access_policy)


def register_access_policy_change_request(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    if service.allow_policy_hot_reload:

        @mcp.tool(
            description=(
                "Stage a request to widen the access policy so agents and external file "
                "tools may use additional local directories. This grants nothing by "
                "itself: it records the paths and mode and returns a one-time challenge. "
                "Show the user the exact paths and mode and wait for their reply, then "
                "call access_policy_change_approve. Use external_access_request for a "
                "temporary in-memory grant lasting at most 10 minutes; this policy "
                "change persists in access-policy.json and takes effect immediately. "
                "The staged capability is frozen here "
                "and cannot be raised at confirmation time. The server's own code, "
                "policy and log directories, system directories, filesystem roots, "
                "credential-named paths, and anything an explicit deny rule covers are "
                "always refused."
            ),
            annotations=WRITE_IDEMPOTENT,
        )
        def access_policy_change_request(
            paths: list[str],
            mode: str = "read",
            allow_exec: bool = False,
            note: str = "",
        ) -> dict[str, Any]:
            return call_label(
                "access_policy_change_request",
                "<access-policy>",
                lambda: service.policy_change_request(paths, mode, allow_exec, note),
            )

        @mcp.tool(
            description=(
                "Commit one directory-access request that access_policy_change_request "
                "already staged and the user has reviewed. The effect is to widen the "
                "access policy immediately, without a restart. This tool cannot choose, "
                "change, or broaden paths or permissions: it only commits the pending "
                "request named by request_id, whose capability was fixed when it was "
                "staged. It requires that request's one-time challenge and the user's "
                "own confirmation word, which is recorded with the call."
            ),
            annotations=WRITE_IDEMPOTENT,
        )
        def access_policy_change_approve(
            request_id: str, challenge: str, confirmation: str = ""
        ) -> dict[str, Any]:
            return call_label(
                "access_policy_change_approve",
                "<access-policy>",
                lambda: service.policy_change_approve(
                    request_id, challenge, confirmation
                ),
            )

        @mcp.tool(
            description=(
                "Discard one staged directory-access request without applying it. The "
                "access policy is left unchanged."
            ),
            annotations=WRITE_IDEMPOTENT,
        )
        def access_policy_change_cancel(request_id: str) -> dict[str, Any]:
            return call_label(
                "access_policy_change_cancel",
                "<access-policy>",
                lambda: service.policy_change_cancel(request_id),
            )

        @mcp.tool(
            description=(
                "List directory-access requests that are staged and still awaiting the "
                "user's decision, with their paths, mode and expiry. Read-only."
            ),
            annotations=READ_ONLY,
        )
        def access_policy_change_status() -> dict[str, Any]:
            return call_label(
                "access_policy_change_status",
                "<access-policy>",
                service.policy_change_status,
            )
