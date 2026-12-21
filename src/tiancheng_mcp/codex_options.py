"""Codex invocation options: the MCP-visible input type and its validation."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping, TypedDict

from .agent_options import AgentOptions, PathOption


_CODEX_CONFIG_KEY = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_CODEX_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_CODEX_THREAD_SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_CODEX_PROTECTED_CONFIG_ROOTS = frozenset(
    {
        "approval_policy",
        "approvals_reviewer",
        "default_permissions",
        "include_permissions_instructions",
        "permissions",
        "windows",
        "hooks",
        "notify",
        "mcp_servers",
        "model_providers",
        "plugins",
        "profiles",
        "sandbox_mode",
        "sandbox_workspace_write",
        "shell_environment_policy",
    }
)
# These features select a sandbox backend or change permission/approval tools.
# Reserve both current names and schema-listed compatibility names to the host.
_CODEX_PROTECTED_FEATURES = frozenset(
    {
        "elevated_windows_sandbox",
        "enable_experimental_windows_sandbox",
        "experimental_windows_sandbox",
        "windows_sandbox_service",
        "use_linux_sandbox_bwrap",
        "exec_permission_approvals",
        "request_permissions",
        "request_permissions_tool",
        "guardian_approval",
        "write_stdin_approval",
        "codex_hooks",
        "hooks",
        "plugin_hooks",
    }
)
_CODEX_SECRET_CONFIG_SEGMENTS = frozenset(
    {
        "api_key",
        "api-key",
        "credential",
        "env_http_headers",
        "experimental_bearer_token",
        "http_headers",
        "password",
        "secret",
        "token",
    }
)
_CODEX_REASONING_EFFORTS = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
)
_CODEX_OPTION_KEYS = frozenset(
    {
        "model",
        "reasoning_effort",
        "model_provider",
        "route",
        "config",
        "enable",
        "disable",
        "strict_config",
        "images",
        "oss",
        "local_provider",
        "ask_for_approval",
        "search",
        "approve_for_me",
        "manual_approval",
        "add_dirs",
        "dangerously_bypass_approvals_and_sandbox",
        "dangerously_bypass_hook_trust",
        "thread_source",
        "skip_git_repo_check",
        "ephemeral",
        "ignore_user_config",
        "ignore_rules",
        "output_schema",
        "color",
        "output_last_message",
        "review_uncommitted",
        "review_base",
        "review_commit",
        "review_title",
    }
)


class CodexOptionsInput(TypedDict, total=False):
    """MCP-visible Codex invocation controls.

    Fields may be null on an ``agent_run`` override to remove a session
    default. The service normalizes this object before it reaches the adapter.
    """

    model: str | None
    reasoning_effort: str | None
    model_provider: str | None
    route: str | None
    config: list[str] | None
    enable: list[str] | None
    disable: list[str] | None
    strict_config: bool | None
    images: list[str] | None
    oss: bool | None
    local_provider: str | None
    ask_for_approval: str | None
    search: bool | None
    approve_for_me: bool | None
    manual_approval: bool | None
    add_dirs: list[str] | None
    dangerously_bypass_approvals_and_sandbox: bool | None
    dangerously_bypass_hook_trust: bool | None
    thread_source: str | None
    skip_git_repo_check: bool | None
    ephemeral: bool | None
    ignore_user_config: bool | None
    ignore_rules: bool | None
    output_schema: str | None
    color: str | None
    output_last_message: str | None
    review_uncommitted: bool | None
    review_base: str | None
    review_commit: str | None
    review_title: str | None


def _codex_text(value: object, label: str, *, maximum: int = 4096) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be non-empty text")
    if "\x00" in value:
        raise ValueError(f"{label} cannot contain NUL bytes")
    if len(value) > maximum:
        raise ValueError(f"{label} is limited to {maximum} characters")
    return value


def _codex_sequence(
    value: object,
    label: str,
    *,
    maximum_items: int = 32,
    maximum_chars: int = 4096,
) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list of strings")
    if len(value) > maximum_items:
        raise ValueError(f"{label} is limited to {maximum_items} entries")
    return tuple(
        _codex_text(item, f"{label} entry", maximum=maximum_chars) for item in value
    )


def _codex_bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be boolean")
    return value


def _validate_codex_config_key(key: str) -> None:
    segments = tuple(part.casefold() for part in key.split("."))
    if segments[0] in _CODEX_PROTECTED_CONFIG_ROOTS:
        raise PermissionError(
            f"Codex config key {key} requires a separate server-side policy"
        )
    if segments[0] == "features" and (
        len(segments) == 1 or segments[1] in _CODEX_PROTECTED_FEATURES
    ):
        # Whole-table assignments could hide a protected key in an inline table.
        raise PermissionError(
            f"Codex config key {key} requires a separate server-side policy"
        )
    if any(segment in _CODEX_SECRET_CONFIG_SEGMENTS for segment in segments):
        raise PermissionError(
            f"Codex config key {key} may expose credentials or environment data"
        )


_CODEX_BOOLEAN_OPTIONS = frozenset(
    {
        "strict_config",
        "oss",
        "search",
        "approve_for_me",
        "manual_approval",
        "dangerously_bypass_approvals_and_sandbox",
        "dangerously_bypass_hook_trust",
        "skip_git_repo_check",
        "ephemeral",
        "ignore_user_config",
        "ignore_rules",
        "review_uncommitted",
    }
)
_CODEX_SEQUENCE_OPTIONS = frozenset({"config", "enable", "disable", "images", "add_dirs"})
# Text options limited to a fixed set of values: key -> (max chars, allowed, error).
_CODEX_CHOICE_OPTIONS = {
    "local_provider": (32, frozenset({"lmstudio", "ollama"}), "local_provider must be lmstudio or ollama"),
    "ask_for_approval": (32, frozenset({"on-request", "never"}), "ask_for_approval must be on-request or never"),
    "color": (16, frozenset({"always", "never", "auto"}), "color must be always, never, or auto"),
}


def normalize_codex_options(
    value: Mapping[str, Any] | None,
    *,
    allow_null: bool = False,
) -> dict[str, Any]:
    """Validate a Codex options object while preserving explicit field order.

    ``allow_null`` is used for per-run overrides, where null removes a session
    default. The returned mapping contains only fields supplied by the caller.
    """

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("codex options must be an object")
    unknown = sorted(set(value) - _CODEX_OPTION_KEYS)
    if unknown:
        raise ValueError("Unknown Codex option fields: " + ", ".join(unknown))
    normalized: dict[str, Any] = {}
    for key, raw in value.items():
        if raw is None:
            if not allow_null:
                raise ValueError(f"Codex option {key} cannot be null")
            normalized[key] = None
        else:
            normalized[key] = _normalize_codex_option(key, raw)
    return normalized


def _normalize_codex_option(key: str, raw: object) -> Any:
    if key in _CODEX_BOOLEAN_OPTIONS:
        enabled = _codex_bool(raw, key)
        if enabled and key in {"ignore_rules", "ignore_user_config"}:
            raise PermissionError(
                f"Codex option {key} requires a separate server-side policy"
            )
        return enabled
    if key in _CODEX_SEQUENCE_OPTIONS:
        return _normalize_codex_sequence_option(key, raw)
    if key in _CODEX_CHOICE_OPTIONS:
        maximum, allowed, error = _CODEX_CHOICE_OPTIONS[key]
        choice = _codex_text(raw, key, maximum=maximum)
        if choice not in allowed:
            raise ValueError(error)
        return choice
    if key == "reasoning_effort":
        effort = _codex_text(raw, key, maximum=16)
        if effort not in _CODEX_REASONING_EFFORTS:
            raise ValueError(
                "reasoning_effort must be one of: "
                + ", ".join(sorted(_CODEX_REASONING_EFFORTS))
            )
        return effort
    if key == "thread_source":
        source = _codex_text(raw, key, maximum=128)
        if not _CODEX_THREAD_SOURCE.fullmatch(source):
            raise ValueError("thread_source contains invalid characters")
        if source != "tiancheng-mcp":
            raise PermissionError(
                "thread_source is server-owned and must be tiancheng-mcp"
            )
        return source
    if key in {"model", "model_provider"}:
        # These are opaque native Codex identifiers. They are separate
        # argv values (never shell text), so avoid rejecting future model
        # or registered-provider naming schemes TianCheng does not know.
        return _codex_text(raw, key, maximum=256)
    if key == "route":
        route = _codex_text(raw, key, maximum=256)
        if "\r" in route or "\n" in route:
            raise ValueError("route cannot contain line breaks")
        return route
    return _codex_text(raw, key)


def _normalize_codex_sequence_option(key: str, raw: object) -> tuple[str, ...]:
    maximum_items = 64 if key == "config" else 32
    maximum_chars = 8192 if key == "config" else 4096
    items = _codex_sequence(
        raw,
        key,
        maximum_items=maximum_items,
        maximum_chars=maximum_chars,
    )
    if key == "config":
        for item in items:
            config_key, separator, _config_value = item.partition("=")
            if not separator or not _CODEX_CONFIG_KEY.fullmatch(config_key):
                raise ValueError(
                    "config entries must use a dotted key=value form"
                )
            _validate_codex_config_key(config_key)
    if key in {"enable", "disable"} and any(
        not _CODEX_NAME.fullmatch(item) for item in items
    ):
        raise ValueError(f"{key} entries contain an invalid feature name")
    if key in {"enable", "disable"} and any(
        item.casefold().split(".", 1)[0] in _CODEX_PROTECTED_FEATURES
        for item in items
    ):
        raise PermissionError(
            "Codex security feature changes require a separate server-side policy"
        )
    return items


def merge_codex_options(
    defaults: Mapping[str, Any] | None,
    overrides: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged = normalize_codex_options(defaults)
    for key, value in normalize_codex_options(overrides, allow_null=True).items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def summarize_codex_options(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a bounded, non-secret summary suitable for MCP payloads."""

    options = normalize_codex_options(value)
    summary: dict[str, Any] = {}
    for key in (
        "model",
        "reasoning_effort",
        "model_provider",
        "strict_config",
        "oss",
        "local_provider",
        "ask_for_approval",
        "search",
        "approve_for_me",
        "thread_source",
        "manual_approval",
        "skip_git_repo_check",
        "ephemeral",
        "ignore_user_config",
        "ignore_rules",
        "color",
    ):
        if key in options:
            summary[key] = options[key]
    if "route" in options:
        summary["route_configured"] = True
    for key in ("config", "enable", "disable", "images", "add_dirs"):
        if key in options:
            summary[f"{key}_count"] = len(options[key])
    for key in ("output_schema", "output_last_message"):
        if key in options:
            summary[f"{key}_configured"] = True
    for key in ("review_base", "review_commit", "review_title"):
        if key in options:
            summary[f"{key}_configured"] = True
    if "review_uncommitted" in options:
        summary["review_uncommitted"] = options["review_uncommitted"]
    return summary


class CodexOptions(AgentOptions):
    input_type = CodexOptionsInput
    actions = frozenset({"continue", "fork", "review"})
    path_options = {
        "images": PathOption("read", True, "file", many=True),
        "add_dirs": PathOption("write", True, "directory", many=True),
        "output_schema": PathOption("read", True, "file"),
        "output_last_message": PathOption("write", False, "file"),
    }

    def normalize(self, value, *, allow_null=False):
        return normalize_codex_options(value, allow_null=allow_null)

    def merge(self, defaults, overrides):
        return merge_codex_options(defaults, overrides)

    def summarize(self, value):
        return summarize_codex_options(value)

    def environment(self, prepared):
        # The registered provider route reaches the native launcher as AWZ_ROUTE.
        return {"AWZ_ROUTE": str(prepared["route"])} if "route" in prepared else None

    def launch_context(self, prepared):
        return {
            "requested_approval_policy": prepared.get("ask_for_approval"),
            "requested_auto_review": bool(prepared.get("approve_for_me")),
            "requested_additional_write_roots": list(prepared.get("add_dirs", ())),
        }

    def manual_approval(self, prepared):
        return bool(prepared.get("manual_approval"))

    def manual_launch(self, prefix, *, prompt, cwd, sandbox, profile, options, native_id,
                      runtime_home, environment, action):
        from .codex_approvals import ManualApprovalParser, load_manual_profile

        if action != "continue":
            raise ValueError("Manual approval requires a Codex continue run")
        native_home = Path(runtime_home or environment.get("CODEX_HOME") or (
            Path(environment.get("USERPROFILE") or str(Path.home())) / ".codex"))
        parser = ManualApprovalParser(
            prompt=prompt, cwd=cwd, sandbox=sandbox,
            config=load_manual_profile(native_home, profile.provider_profile),
            options=dict(options), native_id=native_id,
        )
        return parser, [*prefix, "app-server"]


RULES = CodexOptions()
