"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any


from .tool_registration import ToolRegistration, READ_ONLY


def register_agent_catalog(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description=(
            "Query the metadata-only local agent conversation catalog. Actions: providers, "
            "sources, refresh, list, inspect. refresh and inspect take a source_id or "
            "conversation_ref obtained from sources/list; call those first. Sources are "
            "configured only from the local TianCheng control surface; this tool cannot add "
            "paths or read raw transcripts. refresh may continue as a background job."
        ),
        annotations=READ_ONLY,
    )
    def agent_catalog(
        action: str,
        source_id: str = "",
        provider: str = "",
        conversation_ref: str = "",
        query: str = "",
        cursor: int = 0,
        limit: int = 50,
        max_bytes: int = 131072,
    ) -> dict[str, Any]:
        if action == "providers":
            return call_label(
                "agent_catalog_providers",
                "<agent-catalog>",
                service.agent_catalog_providers,
            )
        if action == "sources":
            return call_label(
                "agent_catalog_sources",
                "<agent-catalog>",
                service.agent_catalog_sources,
            )
        if action == "refresh":
            if not source_id:
                # "source_id is invalid" tells a caller nothing about where to
                # get one, and refreshing every source implicitly could be a
                # long unbounded scan the caller did not ask for.
                raise ValueError(
                    "refresh requires source_id; call action='sources' first to "
                    "list the configured source ids"
                )
            return call_label(
                "agent_catalog_refresh",
                "<agent-source>",
                lambda: service.agent_catalog_refresh(source_id),
            )
        if action == "list":
            return call_label(
                "agent_catalog_list",
                "<agent-catalog>",
                lambda: service.agent_catalog_list(
                    provider, source_id, query, cursor, limit, max_bytes
                ),
            )
        if action == "inspect":
            return call_label(
                "agent_catalog_inspect",
                "<agent-conversation>",
                lambda: service.agent_catalog_inspect(conversation_ref),
            )
        raise ValueError(
            "action must be providers, sources, refresh, list, or inspect"
        )
