"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
from pathlib import PureWindowsPath
from typing import Any, Literal, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import ToolAnnotations, CallToolResult, TextContent
from pydantic import ValidationError, StrictFloat, StrictInt

from . import __version__
from .jobs import JobCancelled
from .service import TianChengService
from .attachment_io import FileReference


from .tool_registration import (_audit_path, _instructions, _exception_group_message, READ_ONLY, WRITE_IDEMPOTENT, WRITE, DESTRUCTIVE, EXECUTION, OPEN_WORLD_WRITE, OPEN_WORLD_DESTRUCTIVE, ToolRegistration)
from . import tools_agents, tools_catalog, tools_external, tools_files, tools_git, tools_grants, tools_media, tools_policy, tools_processes, tools_workspace


class _MediaSafeServer(MCPServer):
    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            # SDK argument validation happens before our handler. Its default
            # ValidationError text includes input values, including signed URLs.
            if name == 'import_attachment' and isinstance(exc.__cause__, ValidationError):
                raise ToolError('Invalid attachment arguments; check FileRef fields and idempotency_key') from None
            raise



def create_server(service: TianChengService) -> MCPServer:
    mcp = _MediaSafeServer(
        name="tiancheng-local-mcp",
        title="TianCheng Local MCP",
        description="Workspace-jailed local file and Git tools for the configured workspace",
        version=__version__,
        instructions=_instructions(service),
    )

    context = ToolRegistration(mcp, service)
    tools_media.register_read_image(context)
    tools_external.register_external_export_file(context)
    tools_media.register_exported_resource(context)
    tools_external.register_external_read_image(context)
    tools_media.register_import_attachment(context)
    tools_workspace.register_workspace_info(context)
    tools_catalog.register_agent_catalog(context)
    tools_workspace.register_job_status(context)
    tools_policy.register_access_policy_explain(context)
    tools_policy.register_access_policy_change_request(context)
    tools_grants.register_external_access_request(context)
    tools_external.register_external_list_dir(context)
    tools_external.register_external_search_text(context)
    tools_processes.register_external_run_command(context)
    tools_files.register_list_dir(context)
    tools_files.register_write_text(context)
    tools_files.register_mkdir(context)
    tools_files.register_trash_restore(context)
    tools_git.register_git_status(context)
    if service.allow_exec:
        tools_git.register_git_remote_list(context)
        tools_git.register_git_fetch(context)
        tools_processes.register_run_command(context)
        tools_processes.register_process_output(context)
        tools_agents.register_agent_session(context)
        tools_agents.register_agent_run(context)
        tools_agents.register_agent_approval(context)
    return mcp
