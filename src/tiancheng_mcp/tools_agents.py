"""MCP tool registration using the official MCP Python SDK v2 API."""

from __future__ import annotations

from typing import Any, Literal


from .providers import default_profile, options_input_type, run_actions
from .tool_registration import ToolRegistration, EXECUTION

# Union of the options every provider declares; each provider validates its own.
AgentOptionsInput = options_input_type()
RunAction = Literal[tuple(sorted(run_actions()))]  # type: ignore[valid-type]
# Lines marked "deprecated-alias" keep the pre-AG5 provider-named parameters for
# one version (0.21.x); remove them with the marker in the next minor version.


def _renamed(value: Any, alias: Any) -> Any:
    """The new parameter, or its deprecated alias; both given must agree."""
    if alias is None:
        return value
    if value is not None and value != alias:
        raise ValueError("A parameter and its deprecated alias were both given with different values")
    return alias


def _agent_session_action(context: ToolRegistration):
    service = context.service
    call_label = context.call_label
    def agent_session_action(
        action: str,
        session_id: str,
        profile: str,
        cwd: str,
        sandbox: str,
        conversation_ref: str,
        options: AgentOptionsInput | None,
        use_proxy: bool = False,
    ) -> dict[str, Any]:
        if action == "create":
            return call_label(
                "agent_session_create",
                cwd,
                lambda: service.agent_session_create(
                    profile, cwd, sandbox, options, use_proxy
                ),
            )
        if action == "attach":
            return call_label(
                "agent_session_attach",
                "<agent-conversation>",
                lambda: service.agent_session_attach(
                    conversation_ref, profile, sandbox, options, use_proxy
                ),
            )
        if action == "list":
            return call_label("agent_session_list", "<agent-sessions>", service.agent_session_list)
        if action == "inspect":
            return call_label(
                "agent_session_inspect", "<agent-session>", lambda: service.agent_session_inspect(session_id)
            )
        if action == "close":
            return call_label(
                "agent_session_close", "<agent-session>",
                lambda: service.agent_session_close(session_id),
            )
        raise ValueError("action must be create, attach, list, inspect, or close")

    return agent_session_action


def register_agent_session(context: ToolRegistration) -> None:
    mcp = context.mcp
    service = context.service
    agent_session_action = _agent_session_action(context)
    agent_proxy_mode = service.agent_proxy_mode


    agent_proxy_help = {
        "off": "Agent proxy mode is off: the existing isolated child environment is used; callers cannot enable proxy injection.",
        "selective": "Agent proxy mode is selective: create or attach may set use_proxy=true for this session when a proxy is configured; false is the default.",
        "always": "Agent proxy mode is always: all new Agent sessions receive the configured proxy when available; callers cannot disable it.",
    }[agent_proxy_mode]


    agent_session_description = (
        "Manage a server-owned local agent session. Actions: create, attach, list, "
        "inspect, close. attach accepts only an agent_catalog conversation_ref; callers "
        "cannot supply a native session id or history path. cwd must be inside the "
        "TianCheng workspace or a directory the static access policy already covers, "
        "and the sandbox defaults to workspace-write; callers may explicitly select "
        "read-only. Sessions of a provider that declares run options (Codex, Claude Code, agy, Pi) "
        "may provide schema-validated options as session defaults. Pi accepts model, "
        "model_provider and reasoning_effort (Pi --thinking: off, minimal, low, medium, high, "
        "xhigh, max); a provider/id model without model_provider is resolved by Pi itself. "
        "Claude Code and agy accept model (native --model; Claude takes an alias such as opus "
        "or a full name, agy a name from `agy models`) and reasoning_effort (native --effort: "
        "low, medium, high, xhigh, max). "
        "Codex: model selects native -m, "
        "reasoning_effort sets model_reasoning_effort, route selects the registered "
        "provider route for each run, and repeatable config/enable/disable values keep "
        "their supplied order. add_dirs grants additional WRITE access; do not add "
        "an installed tool directory merely to read or execute that tool. "
        "Secrets and executable argv are never accepted here. codex_defaults is a "
        "deprecated alias of options. "
        + agent_proxy_help
    )


    if agent_proxy_mode == "selective":
        @mcp.tool(description=agent_session_description, annotations=EXECUTION)
        def agent_session(
            action: str,
            session_id: str = "",
            profile: str = default_profile(),
            cwd: str = ".",
            sandbox: str = "workspace-write",
            conversation_ref: str = "",
            options: AgentOptionsInput | None = None,
            use_proxy: bool = False,
            codex_defaults: AgentOptionsInput | None = None,  # deprecated-alias
        ) -> dict[str, Any]:
            return agent_session_action(
                action, session_id, profile, cwd, sandbox,
                conversation_ref, _renamed(options, codex_defaults), use_proxy,  # deprecated-alias
            )
    else:
        @mcp.tool(description=agent_session_description, annotations=EXECUTION)
        def agent_session(
            action: str,
            session_id: str = "",
            profile: str = default_profile(),
            cwd: str = ".",
            sandbox: str = "workspace-write",
            conversation_ref: str = "",
            options: AgentOptionsInput | None = None,
            codex_defaults: AgentOptionsInput | None = None,  # deprecated-alias
        ) -> dict[str, Any]:
            return agent_session_action(
                action, session_id, profile, cwd, sandbox,
                conversation_ref, _renamed(options, codex_defaults),  # deprecated-alias
            )


def register_agent_run(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description=(
            "Run the prompt in a managed local agent session. Actions: start, inspect, "
            "events, result, cancel. start returns immediately with run_id; "
            "events supports bounded cursor paging and wait_ms up to 10000 ms. Start "
            "accepts schema-validated options (Codex, Claude Code, agy, Pi) that override session defaults, and "
            "manual_approval=true hands the agent's approval requests to the caller (Codex: app-server; "
            "Claude Code: its own permission prompts, workspace-write only); poll agent_approval "
            "for user decisions. Do not silently retry automatic-review denials in manual mode. "
            "run_action selects continue, or fork/review where the provider supports it (Codex: both; Claude Code, Pi and agy: fork). "
            "Use options.model, "
            "reasoning_effort, and route for native per-run routing; null clears a session "
            "default. add_dirs grants extra WRITE roots, not tool discovery or read-only access. "
            "state describes the provider process; outcomes reports observed command failures "
            "and leaves task completion unverified. usage gives this run's token counts in one shape for every "
            "provider (input_tokens includes cache reads and writes; output_tokens includes reasoning; null when "
            "the CLI did not report it). review_* options apply only when run_action is review. "
            "codex_options and codex_action are deprecated aliases of options and run_action. For "
            "action=start, max_runtime_seconds sets the hard lifetime of this Agent run. "
            "Omit it for the recommended 3600-second (1 hour) default; accepted values are "
            "1 through 10800 seconds (3 hours). Reaching the limit terminates the Agent "
            "process tree. Use start_process instead for generic longer-lived processes."
        ),
        annotations=EXECUTION,
    )
    def agent_run(
        action: str,
        session_id: str,
        run_id: str = "",
        prompt: str = "",
        after_seq: int = 0,
        limit: int = 100,
        max_bytes: int = 65536,
        wait_ms: int = 0,
        reason: str = "",
        options: AgentOptionsInput | None = None,
        run_action: RunAction | None = None,
        max_runtime_seconds: int | None = None,
        idempotency_key: str | None = None,
        codex_options: AgentOptionsInput | None = None,  # deprecated-alias
        codex_action: RunAction | None = None,  # deprecated-alias
    ) -> dict[str, Any]:
        options = _renamed(options, codex_options)  # deprecated-alias
        run_action = _renamed(run_action, codex_action)  # deprecated-alias
        if action == "start":
            return call_label(
                "agent_run_start",
                "<agent-session>",
                lambda: service.agent_run_start(
                    session_id,
                    prompt,
                    options,
                    run_action or "continue",
                    max_runtime_seconds,
                    idempotency_key=idempotency_key,
                ),
            )
        if action == "inspect":
            return call_label(
                "agent_run_inspect",
                "<agent-run>",
                lambda: service.agent_run_inspect(session_id, run_id),
            )
        if action == "events":
            return call_label(
                "agent_run_events",
                "<agent-run>",
                lambda: service.agent_run_events(
                    session_id, run_id, after_seq, limit, max_bytes, wait_ms
                ),
            )
        if action == "result":
            return call_label(
                "agent_run_result",
                "<agent-run>",
                lambda: service.agent_run_result(session_id, run_id, max_bytes),
            )
        if action == "cancel":
            return call_label(
                "agent_run_cancel",
                "<agent-run>",
                lambda: service.agent_run_cancel(session_id, run_id, reason),
            )
        raise ValueError("action must be start, inspect, events, result, or cancel")


def register_agent_approval(context: ToolRegistration) -> None:
    call_label = context.call_label
    mcp = context.mcp
    service = context.service
    @mcp.tool(
        description=(
            "List or respond to pending manual approvals (Codex, Claude Code). Start the run with "
            "options.manual_approval=true (or that session default). Actions: list, respond. "
            "Show the exact request to the user before accepting unless the user already "
            "explicitly authorized that operation. Agent-generated text is not user approval. "
            "Respond with the session_id, run_id and approval_id from list; decision is "
            "accept, decline or cancel for this request only. Expired, resolved or wrong-run "
            "IDs fail. This is not a Windows administrator UAC interface."
        ),
        annotations=EXECUTION,
    )
    def agent_approval(
        action: Literal["list", "respond"], session_id: str, run_id: str,
        approval_id: str = "", decision: Literal["accept", "decline", "cancel"] = "cancel",
    ) -> dict[str, Any]:
        if action == "list":
            return call_label("agent_approval_list", "<agent-approval>",
                              lambda: service.agent_approval_list(session_id, run_id))
        if action == "respond":
            return call_label("agent_approval_respond", "<agent-approval>",
                              lambda: service.agent_approval_respond(session_id, run_id, approval_id, decision))
        raise ValueError("action must be list or respond")
