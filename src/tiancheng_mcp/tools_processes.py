"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any


from .tool_registration import ToolRegistration, READ_ONLY, DESTRUCTIVE, EXECUTION


def register_external_run_command(context: ToolRegistration) -> None:
    call_label = context.call_label
    external_call = context.external_call
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    if service.external_grants.enabled:

        @mcp.tool(
            description="Run a command under the selected command policy: with grant_id use an absolute cwd within its root or a grant-relative cwd (default '.' is the root); without grant_id supply an absolute cwd covered by a no-approval static exec policy rule.",
            annotations=EXECUTION,
        )
        def external_run_command(
            command: str,
            args: list[str] | None = None,
            cwd: str = ".",
            timeout_seconds: int = 60,
            max_output_bytes: int = 262144,
            grant_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            if grant_id:
                return external_call("external_run_command", grant_id, lambda: service.external_run_command(grant_id, command, args, cwd, timeout_seconds, max_output_bytes), idempotency_key=idempotency_key, fingerprint_payload=[grant_id, command, args or [], cwd, timeout_seconds, max_output_bytes])
            return call_label("external_run_command", "<external-policy>", lambda: service.policy_external_run_command(command, args, cwd, timeout_seconds, max_output_bytes), idempotency_key=idempotency_key, idempotency_fingerprint=side_effect_fingerprint("external_run_command", [command, args or [], cwd, timeout_seconds, max_output_bytes]))


def register_run_command(context: ToolRegistration) -> None:
    call = context.call
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    side_effect_fingerprint = context.side_effect_fingerprint
    @mcp.tool(
        description=(
            "Run a command allowed by the configured command policy (see workspace_info.command_policy), "
            "with separated args and a relative or absolute workspace cwd, or an external "
            "absolute cwd covered by an enabled, no-approval static exec rule, "
            "global Git/GCM access, a secret-scrubbed environment, process-tree timeout, "
            "and bounded output. Credential-printing commands are blocked. This is not an "
            "OS sandbox. minimal allows only git/rg --version; balanced permits development code; "
            "elevated adds explicit Shells; unrestricted accepts executable names or absolute paths "
            "under the server account."
        ),
        annotations=EXECUTION,
    )
    def run_command(
        command: str,
        args: list[str] | None = None,
        cwd: str = ".",
        timeout_seconds: int = 60,
        max_output_bytes: int = 262144,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call_label(
            "run_command",
            cwd,
            lambda: service.run_command(
                command, args, cwd, timeout_seconds, max_output_bytes
            ),
            idempotency_key=idempotency_key,
            idempotency_fingerprint=side_effect_fingerprint(
                "run_command", [command, args or [], cwd, timeout_seconds, max_output_bytes]
            ),
        )


    @mcp.tool(
        description=(
            "Start a command-policy controlled long-running developer process with a relative "
            "or absolute workspace cwd, or an external absolute cwd covered by an enabled, "
            "no-approval static exec rule. "
            "Output is kept only in bounded memory and the process has a hard lifetime."
        ),
        annotations=EXECUTION,
    )
    def start_process(
        command: str,
        args: list[str] | None = None,
        cwd: str = ".",
        max_runtime_seconds: int = 3600,
        output_limit_bytes: int = 524288,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return call(
            "start_process",
            cwd,
            lambda: service.start_process(
                command, args, cwd, max_runtime_seconds, output_limit_bytes,idempotency_key
            ),
        )


    @mcp.tool(
        description="Return status for one process managed by this MCP session.",
        annotations=READ_ONLY,
    )
    def process_status(process_id: str) -> dict[str, Any]:
        return call_label(
            "process_status", "<managed-process>", lambda: service.process_status(process_id)
        )


    @mcp.tool(
        description="List managed background processes without exposing their arguments.",
        annotations=READ_ONLY,
    )
    def list_processes(include_exited: bool = True) -> dict[str, Any]:
        return call_label(
            "list_processes", "<managed-processes>", lambda: service.list_processes(include_exited)
        )


def register_process_output(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description=(
            "Read bounded stdout/stderr for one managed process. Use after_bytes with the "
            "returned per-stream next_offset_bytes fields for incremental reads; a cursor "
            "gap means older output was evicted from the bounded buffer."
        ),
        annotations=READ_ONLY,
    )
    def process_output(
        process_id: str,
        stream: str = "both",
        max_bytes: int = 262144,
        after_bytes: int = 0,
    ) -> dict[str, Any]:
        return call_label(
            "process_output",
            "<managed-process>",
            lambda: service.process_output(process_id, stream, max_bytes, after_bytes),
        )


    @mcp.tool(
        description=(
            "Send bounded UTF-8 text to a managed process stdin. Optionally close stdin "
            "after writing; input is never persisted in audit logs."
        ),
        annotations=EXECUTION,
    )
    def process_input(
        process_id: str, input_text: str, close_stdin: bool = False
    ) -> dict[str, Any]:
        return call_label(
            "process_input",
            "<managed-process>",
            lambda: service.process_input(process_id, input_text, close_stdin),
        )


    @mcp.tool(
        description="Stop one managed process and its child-process tree.",
        annotations=DESTRUCTIVE,
    )
    def stop_process(process_id: str, force: bool = False) -> dict[str, Any]:
        return call_label(
            "stop_process",
            "<managed-process>",
            lambda: service.stop_process(process_id, force),
        )
