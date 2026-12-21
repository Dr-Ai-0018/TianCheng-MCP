"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations


from .tool_registration import ToolRegistration, READ_ONLY, WRITE_IDEMPOTENT, WRITE, DESTRUCTIVE


def register_external_access_request(context: ToolRegistration) -> None:
    call_label = context.call_label
    external_tool = context.external_tool
    service = context.service
    @external_tool(
        description=(
            "Request a temporary capability for an absolute directory outside the configured workspace. "
            "The request remains pending until external_access_approve receives the one-time "
            "challenge and explicit confirmation='批准'. This does not grant access by itself. "
            "The grant lasts only in this MCP session, at most 10 minutes, and expires "
            "on restart. For persistent access use access_policy_change_request instead."
        ),
        annotations=WRITE_IDEMPOTENT,
    )
    def external_access_request(
        path: str,
        mode: str = "read",
        ttl_seconds: int = 600,
        reason: str = "",
    ) -> dict[str, object]:
        return call_label(
            "external_access_request",
            "<external-request>",
            lambda: service.request_external_access(path, mode, ttl_seconds, reason),
        )


    @external_tool(
        description=(
            "Approve one pending external access request after explicit user confirmation. "
            "Submit the one-time non-secret challenge returned by external_access_request "
            "and confirmation='批准'. The resulting grant expires automatically."
        ),
        annotations=WRITE,
    )
    def external_access_approve(request_id: str, challenge: str, confirmation: str = "") -> dict[str, object]:
        return call_label(
            "external_access_approve",
            "<external-request>",
            lambda: service.approve_external_access(request_id, challenge, confirmation),
        )


    @external_tool(
        description="List pending requests and active temporary external grants.",
        annotations=READ_ONLY,
    )
    def external_grant_status() -> dict[str, object]:
        return call_label(
            "external_grant_status",
            "<external-grants>",
            service.external_grant_status,
        )


    @external_tool(
        description="Immediately revoke one active external grant; subsequent calls fail.",
        annotations=DESTRUCTIVE,
    )
    def revoke_external_access(grant_id: str) -> dict[str, object]:
        return call_label(
            "revoke_external_access",
            "<external-grant>",
            lambda: service.revoke_external_access(grant_id),
        )


    @external_tool(
        description="Cancel a pending external access request before it is approved.",
        annotations=DESTRUCTIVE,
    )
    def external_access_cancel(request_id: str) -> dict[str, object]:
        return call_label(
            "external_access_cancel",
            "<external-request>",
            lambda: service.cancel_external_access_request(request_id),
        )
