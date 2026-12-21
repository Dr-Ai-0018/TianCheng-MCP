"""The Codex CLI adapter and its JSONL event parser."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Any, Mapping

from .agent_adapters import (
    synthetic_event,
    AdapterCapabilities,
    AgentEventParser,
    AgentProfile,
    DiscoveryContext,
    HistoryHome,
    MAX_AGENT_PROMPT_CHARS,
    MAX_EVENT_DATA_BYTES,
    NATIVE_SESSION_ID,
    NormalizedEvent,
    observe_parser_event,
    redact_text,
)
from .agent_usage import UsageMeter
from .codex_profile import RULES as PROFILE_RULES, default_codex_home
from .codex_rollout import last_turn_model
from .codex_catalog import HISTORY
from .codex_options import RULES as OPTIONS_RULES, normalize_codex_options


def _desktop_codex_roots() -> tuple[Path, ...]:
    """Install roots of the Codex Desktop app's private, versioned builds."""
    roots: list[Path] = []
    for name in ("LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(name)
        if not base:
            continue
        try:
            roots.append((Path(base) / "OpenAI" / "Codex").resolve())
        except OSError:
            continue
    return tuple(roots)


def _is_standalone_codex(codex_path: Path) -> bool:
    """A native codex.exe inside the official standalone installer's package.

    That package (``~/.codex/packages/standalone/releases/<version>``) carries
    ``codex-package.json`` naming this entrypoint and its codex-resources, which
    the native runtime locates on its own, without the npm launcher.
    """
    package_root = codex_path.parent.parent
    try:
        manifest = json.loads((package_root / "codex-package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False
    entrypoint = manifest.get("entrypoint")
    resources = manifest.get("resourcesDir")
    if not isinstance(entrypoint, str) or not isinstance(resources, str):
        return False
    try:
        return (package_root / entrypoint).resolve() == codex_path and (package_root / resources).is_dir()
    except OSError:
        return False


def discover_codex_launcher(node: list[str] | None) -> list[str] | None:
    """The npm-managed or standalone-installed Codex CLI, never a Desktop build.

    The npm launcher supplies CODEX_MANAGED_PACKAGE_ROOT so the native runtime
    resolves its own codex-resources (sandbox setup helper and command runner);
    the standalone package's codex.exe finds them through its package manifest.
    Keep this service's launcher selection stable when Desktop updates change
    PATH. Different build numbers alone do not establish marker
    incompatibility or prevent CLI/Desktop coexistence; setup also depends on
    home state.
    """
    codex_executable = shutil.which("codex") or shutil.which("codex.exe")
    if not codex_executable:
        return None
    codex_path = Path(codex_executable).resolve()
    if any(codex_path.is_relative_to(root) for root in _desktop_codex_roots()):
        return None  # Never mix a Desktop build with the npm-managed release.
    if codex_path.suffix.casefold() in {".cmd", ".ps1"}:
        codex_script = codex_path.parent / "node_modules/@openai/codex/bin/codex.js"
        return [*node, str(codex_script)] if node and codex_script.is_file() else None
    if os.name != "nt" or _is_standalone_codex(codex_path):
        return [str(codex_path)]
    return None


def _append_codex_prompt(command: list[str], prompt: str) -> None:
    if prompt.startswith("-"):
        command.append("--")
    command.append(prompt)


class CodexJsonlParser:
    """Normalize Codex JSONL while retaining only bounded event data."""

    def __init__(self) -> None:
        self.next_seq = 0
        self.native_session_id: str | None = None
        self.final_message: str | None = None
        # Its input count already includes cached tokens. Exec JSON names no model;
        # Codex's own session file does (see codex_rollout), under this home.
        self.usage = UsageMeter("codex:turn.completed.usage")
        self.native_home: Path | None = default_codex_home()

    def use_runtime_home(self, runtime_home: object) -> None:
        """The profile's own Codex home, when it has one."""
        if runtime_home is not None:
            self.native_home = Path(runtime_home)

    def feed_line(self, line: str) -> NormalizedEvent | None:
        if not isinstance(line, str) or not line.strip():
            return None
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict):
            return None
        event_type = raw.get("type")
        if event_type == "turn.completed" and isinstance(raw.get("usage"), dict):
            usage = raw["usage"]
            self.usage.record(
                input_tokens=usage.get("input_tokens"), cache_read_tokens=usage.get("cached_input_tokens"),
                cache_write_tokens=usage.get("cache_write_input_tokens"),
                output_tokens=usage.get("output_tokens"), reasoning_tokens=usage.get("reasoning_output_tokens"),
                model=last_turn_model(self.native_home, self.native_session_id))
        data: dict[str, Any] = {}
        normalized_type = "status"
        summary_value: object = event_type or "codex event"
        clipped = False
        if event_type == "thread.started":
            normalized_type = "thread_started"
            candidate = raw.get("thread_id")
            self.native_session_id = (
                candidate
                if isinstance(candidate, str) and NATIVE_SESSION_ID.fullmatch(candidate)
                else None
            )
            data = {"native_session_id": self.native_session_id} if self.native_session_id else {}
            summary_value = "Codex thread started"
        elif event_type == "item.completed":
            item = raw.get("item") if isinstance(raw.get("item"), dict) else {}
            item_type = item.get("type")
            if item_type == "agent_message":
                normalized_type = "agent_message"
                message, clipped = redact_text(item.get("text", ""), MAX_EVENT_DATA_BYTES)
                self.final_message = message
                data = {"text": message}
                summary_value = message
            elif item_type == "command_execution":
                normalized_type = "command_completed"
                code = item.get("exit_code")
                code = code if type(code) is int else None
                status = item.get("status")
                status = status if isinstance(status, str) and status in {"completed", "failed", "in_progress"} else "unknown"
                data = {"item_type": item_type, "exit_code": code, "status": status}
                summary_value = f"Command completed: status={status}, exit_code={code}"
            else:
                data = {"item_type": item_type} if isinstance(item_type, str) else {}
                summary_value = f"Completed {item_type or 'item'}"
        elif event_type in {"error", "turn.failed"}:
            normalized_type = "error"
            message, clipped = redact_text(
                raw.get("message") or raw.get("error") or event_type
            )
            summary_value = message
            data = {"message": message}
        elif isinstance(event_type, str):
            data = {"source_type": event_type}
        summary, summary_clipped = redact_text(summary_value)
        event = NormalizedEvent(
            self.next_seq,
            normalized_type,
            summary,
            data,
            clipped or summary_clipped,
        )
        self.next_seq += 1
        observe_parser_event(self, event, raw)
        return event

    def synthetic_event(
        self, event_type: str, summary_value: object, data: dict[str, Any] | None = None
    ) -> NormalizedEvent:
        return synthetic_event(self, event_type, summary_value, data)


class CodexAdapter:
    provider = "codex"
    display_name = "Codex"
    short_label = "Codex"
    command = "codex"
    default_profile_name = "codex-default"
    history_home = HistoryHome("CODEX_HOME", ".codex", "sessions")
    history_reader = HISTORY
    exec_builtin = True
    profile_rules = PROFILE_RULES
    run_options = OPTIONS_RULES
    capabilities = AdapterCapabilities(
        attach=True,
        resume=True,
        stream=True,
        cancel=True,
        fork=True,
        review=True,
        manual_approval=True,
    )

    def profiles(self) -> tuple[AgentProfile, ...]:
        return (
            AgentProfile(
                name=self.default_profile_name,
                provider=self.provider,
                command=self.command,
                provider_profile="",
                auth_mode="existing-login",
            ),
        )

    def discover_command(self, context: DiscoveryContext) -> list[str] | None:
        return discover_codex_launcher(context.node)

    def probe(self, executable_prefix: list[str] | None) -> bool:
        return bool(executable_prefix)

    def new_parser(self) -> AgentEventParser:
        return CodexJsonlParser()

    def build_command(
        self,
        profile: AgentProfile,
        executable_prefix: list[str],
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        native_session_id: str | None = None,
        invocation_options: Mapping[str, Any] | None = None,
        action: str = "continue",
    ) -> list[str]:
        if profile.provider != self.provider:
            raise ValueError("Agent profile does not belong to the Codex adapter")
        _check_request(profile, prompt, cwd, sandbox, native_session_id, action)
        options = normalize_codex_options(invocation_options)
        _check_options(options, sandbox, native_session_id, action)
        command = [*executable_prefix]
        # Root -a is an interactive option, not inherited by exec. Pass the
        # typed request through exec's config layer without changing reviewer.
        if options.get("search"):
            command.append("--search")
        command.extend(("exec", "--json"))
        command.extend(_exec_arguments(options, profile, cwd, sandbox))
        command.extend(_action_arguments(options, prompt, native_session_id, action))
        return command


def _check_request(
    profile: AgentProfile, prompt: str, cwd: str, sandbox: str,
    native_session_id: str | None, action: str,
) -> None:
    if action not in {"continue", "fork", "review"}:
        raise ValueError("Codex action must be continue, fork, or review")
    if not isinstance(prompt, str) or (action == "continue" and not prompt.strip()):
        raise ValueError("prompt must be non-empty text")
    if prompt == "-":
        raise ValueError("prompt='-' would read from the closed stdin stream")
    if "\x00" in prompt:
        raise ValueError("prompt cannot contain NUL bytes")
    if len(prompt) > MAX_AGENT_PROMPT_CHARS:
        raise ValueError(f"prompt is limited to {MAX_AGENT_PROMPT_CHARS} characters")
    if not isinstance(cwd, str) or not cwd:
        raise ValueError("cwd must be text")
    profile.validate_sandbox(sandbox)
    if native_session_id is not None and (
        not isinstance(native_session_id, str)
        or not NATIVE_SESSION_ID.fullmatch(native_session_id)
    ):
        raise ValueError("native_session_id is invalid")


def _check_options(
    options: Mapping[str, Any], sandbox: str, native_session_id: str | None, action: str,
) -> None:
    review_keys = {
        "review_uncommitted",
        "review_base",
        "review_commit",
        "review_title",
    }
    if review_keys & options.keys() and action != "review":
        raise ValueError("review options require the review Codex action")
    review_targets = sum(
        bool(options.get(key))
        for key in ("review_uncommitted", "review_base", "review_commit")
    )
    if review_targets > 1:
        raise ValueError("review target options are mutually exclusive")
    if action == "fork" and native_session_id is None:
        raise ValueError("fork requires a bound native session id")
    if options.get("dangerously_bypass_approvals_and_sandbox"):
        raise PermissionError(
            "dangerously_bypass_approvals_and_sandbox requires a separate "
            "externally isolated execution policy"
        )
    if options.get("dangerously_bypass_hook_trust"):
        raise PermissionError(
            "dangerously_bypass_hook_trust is not available through remote Agent runs"
        )
    if options.get("approve_for_me") and sandbox != "workspace-write":
        raise ValueError("approve_for_me requires the workspace-write sandbox")
    if options.get("manual_approval"):
        raise ValueError("manual_approval requires the app-server transport")
    if options.get("approve_for_me") and options.get("ask_for_approval") == "never":
        raise ValueError("approve_for_me conflicts with ask_for_approval=never")
    if options.get("color") == "always":
        raise ValueError("color=always is incompatible with the JSONL parser")
    if options.get("ephemeral") and native_session_id and action == "continue":
        raise ValueError("ephemeral cannot be used when resuming a session")
    enabled = set(options.get("enable", ()))
    disabled = set(options.get("disable", ()))
    conflicts = sorted(enabled & disabled)
    if conflicts:
        raise ValueError(
            "A feature cannot be both enabled and disabled: "
            + ", ".join(conflicts)
        )


def _exec_arguments(
    options: Mapping[str, Any], profile: AgentProfile, cwd: str, sandbox: str,
) -> list[str]:
    command: list[str] = []
    # --approve-for-me selects workspace-write itself and conflicts with -s.
    if not options.get("approve_for_me"):
        command.extend(("-s", sandbox))
    if "ask_for_approval" in options:
        command.extend(
            ("-c", "approval_policy=" + json.dumps(options["ask_for_approval"]))
        )
    if profile.provider_profile:  # the Codex CLI -p profile, not the tc profile name
        command.extend(("-p", profile.provider_profile))
    command.extend(("-C", cwd))
    if "model" in options:
        command.extend(("-m", options["model"]))
    if "reasoning_effort" in options:
        command.extend(
            (
                "-c",
                "model_reasoning_effort="
                + json.dumps(options["reasoning_effort"], ensure_ascii=False),
            )
        )
    if "model_provider" in options:
        command.extend(
            (
                "-c",
                "model_provider="
                + json.dumps(options["model_provider"], ensure_ascii=False),
            )
        )
    for config in options.get("config", ()):
        command.extend(("-c", config))
    for feature in options.get("enable", ()):
        command.extend(("--enable", feature))
    for feature in options.get("disable", ()):
        command.extend(("--disable", feature))
    if options.get("strict_config"):
        command.append("--strict-config")
    for image in options.get("images", ()):
        command.extend(("-i", image))
    if options.get("oss"):
        command.append("--oss")
    if "local_provider" in options:
        command.extend(("--local-provider", options["local_provider"]))
    if options.get("approve_for_me"):
        command.append("--approve-for-me")
    for directory in options.get("add_dirs", ()):
        command.extend(("--add-dir", directory))
    if "thread_source" in options:
        command.extend(("--thread-source", options["thread_source"]))
    if options.get("skip_git_repo_check"):
        command.append("--skip-git-repo-check")
    if options.get("ephemeral"):
        command.append("--ephemeral")
    if options.get("ignore_user_config"):
        command.append("--ignore-user-config")
    if options.get("ignore_rules"):
        command.append("--ignore-rules")
    if "output_schema" in options:
        command.extend(("--output-schema", options["output_schema"]))
    if "color" in options:
        command.extend(("--color", options["color"]))
    if "output_last_message" in options:
        command.extend(("-o", options["output_last_message"]))
    return command


def _action_arguments(
    options: Mapping[str, Any], prompt: str, native_session_id: str | None, action: str,
) -> list[str]:
    command: list[str] = []
    if action == "fork":
        command.extend(("fork", str(native_session_id)))
        if prompt:
            _append_codex_prompt(command, prompt)
    elif action == "review":
        command.append("review")
        if options.get("review_uncommitted"):
            command.append("--uncommitted")
        if "review_base" in options:
            command.extend(("--base", options["review_base"]))
        if "review_commit" in options:
            command.extend(("--commit", options["review_commit"]))
        if "review_title" in options:
            command.extend(("--title", options["review_title"]))
        if prompt:
            _append_codex_prompt(command, prompt)
    elif native_session_id:
        command.extend(("resume", native_session_id))
        _append_codex_prompt(command, prompt)
    else:
        _append_codex_prompt(command, prompt)
    return command
