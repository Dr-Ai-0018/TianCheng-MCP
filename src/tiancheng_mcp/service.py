"""Workspace, Git, search, and optional process services."""

from __future__ import annotations

import codecs
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

from . import __version__
from .providers import catalog_provider_ids, default_profile, default_profile_names, discover_commands as discover_provider_commands, display_name as provider_display_name
from .providers import entry_pinned_commands, home_environment_names, profile_rules, profile_rules_for_command, run_options
from dataclasses import replace
from .execution_config import CaptureSettings
from .execution_events import EventSink, OperationContext, CURRENT_OPERATION
from .execution_lifecycle import ProcessObserver, AgentObserver
from .execution_layout import run_from_environment
from .execution_store import ExecutionStore
from .execution_paths import validate_root
from .execution_environment import base_environment, EnvironmentPolicy, validate_names
from .environment_routing import RoutingPolicy, RoutingRuntime, windows_user_value
from .proxy import add_agent_proxy
from .command_policy import CommandPolicy, execution_denied
from .command_discovery import discover_exec_commands
from .agent_catalog import AgentCatalog
from .agent_diagnostics import launch_metadata
from .agent_preflight import runtime_home_preflight
from .agent_adapters import AgentProfile, DiscoveryContext, NormalizedEvent, redact_text
from .agent_sources import _SENSITIVE_COMPONENTS, AgentSourcePolicy
from .agents import (
    AgentProfileRegistry,
    AgentRunState,
    AgentSessionState,
    load_agent_profile_definitions,
)
from .audit import AuditLogger
from .access_context import AccessContext, ContextJail
from .git_runtime import GitRuntime
from .file_operations import coordinate_mutation
from .process_manager import (
    MAX_MANAGED_PROCESSES,
    MAX_PROCESS_HISTORY,
    MAX_PROCESS_HISTORY_BYTES,
    PROCESS_HISTORY_SECONDS,
    Launch,
    ProcessManager,
    iso_timestamp,
    process_status,
    run_process_bounded,
)
from .process_runtime import _ManagedProcess
from .search_runtime import SearchCandidates
from .grants import ExternalGrantManager
from .jobs import JobCancelled, JobManager, current_cancel_event, current_job_id
from .policy import AccessPolicy, AccessPolicyError, AccessRule, _canonical_target
from .security import WorkspaceJail, WorkspaceSecurityError, compile_glob, is_native_absolute_path
from .image_io import ImageMode, read_image as decode_image
from .media_results import MediaStore
from .artifacts import ArtifactStore
from .media_config import MediaSettings
from .attachment_io import FileReference, validate_reference, download_attachment
from .durable_runtime import DurableRuntime
from .agent_runtime_support import AgentSessionCache, _bounded_int, _truncate_utf8
from .agent_approval_runtime import AgentApprovals, AgentApprovalsDependencies
from .agent_run_queries import AgentRunQueries, AgentRunQueriesDependencies
from .agent_run_refresh import AgentRunRefresher, AgentRunRefresherDependencies
from .agent_run_start import AgentRunStarter, AgentRunStarterDependencies
from .agent_sessions import AgentSessions, AgentSessionsDependencies


DEFAULT_READ_BYTES = 256 * 1024
MAX_READ_BYTES = 1024 * 1024
MAX_TEXT_SCAN_BYTES = 8 * 1024 * 1024
MAX_EDIT_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_COMMAND_OUTPUT_BYTES = 256 * 1024
MAX_COMMAND_OUTPUT_BYTES = 1024 * 1024
DEFAULT_MANAGED_OUTPUT_BYTES = 512 * 1024
MAX_MANAGED_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_AGENT_RUNTIME_SECONDS = 3 * 60 * 60
DEFAULT_GIT_OUTPUT_BYTES = 512 * 1024
MAX_LIST_DEPTH = 5
MAX_LIST_ENTRIES = 1000
MAX_GLOB_RESULTS = 1000
MAX_SEARCH_RESULTS = 500
MAX_SEARCH_SCAN_BYTES = 64 * 1024 * 1024
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_HASH_FILE_BYTES = 256 * 1024 * 1024
MAX_GLOB_SCANNED_ENTRIES = 100_000
MAX_SEARCH_SCANNED_FILES = 10_000
DEFAULT_INTERACTIVE_TIMEOUT_SECONDS = 75
MAX_INTERACTIVE_TIMEOUT_SECONDS = 90
_SENSITIVE_GIT_COMMANDS = frozenset(
    {"credential", "credential-cache", "credential-manager", "credential-store"}
)
_GIT_TOKEN_RE = re.compile(
    r"(?i)\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|"
    r"glpat-[A-Za-z0-9_-]+|xox[baprs]-[A-Za-z0-9-]+|sk-[A-Za-z0-9_-]+)\b"
)
_GIT_URL_CREDENTIAL_RE = re.compile(r"(?i)(\b(?:https?|ssh|git)://)[^\s/@:]+:[^\s/@]+@")
_AGENT_ENVIRONMENT_OVERRIDE_NAMES = frozenset({"AWZ_ROUTE"})
_T = TypeVar("_T")

# These operations are strictly bounded and are needed to inspect/stop a busy
# job queue.  Running them inline keeps recovery tools responsive even when all
# background workers are occupied by large scans or commands.
_LIGHTWEIGHT_TOOLS = frozenset(
    {
        "workspace_info",
        "stat",
        "read_text",
        "read_text_chunk",
        "external_stat",
        "external_read_text",
        "external_read_text_chunk",
        "access_policy_explain",
        "access_policy_reload",
        "agent_catalog_providers",
        "agent_catalog_sources",
        "agent_catalog_list",
        "agent_catalog_inspect",
        # Observing a managed process or agent run is the documented polling
        # surface: start returns immediately and the caller loops on
        # output/events with an incremental cursor.  Routing those polls
        # through the job queue would allocate one record per poll and
        # exhaust the bounded record table.
        "process_status",
        "process_output",
        "list_processes",
        "agent_session_list",
        "agent_session_inspect",
        "agent_session_close",
        "agent_run_inspect",
        "agent_run_events",
        "agent_run_result",
        "agent_run_cancel",
        "agent_approval_list",
        "agent_approval_respond",
    }
)


class _NullAudit:
    """Used by scoped external helpers; the outer MCP call is audited."""

    directory = Path()

    def record(self, **_: Any) -> None:
        return


def _redact_git_text(value: str) -> str:
    """Remove common credential forms before Git output reaches MCP clients."""

    redacted = _GIT_URL_CREDENTIAL_RE.sub(r"\1<redacted>@", value)
    redacted = _GIT_TOKEN_RE.sub("<redacted-token>", redacted)
    return redacted[:MAX_COMMAND_OUTPUT_BYTES]


def _detect_encoding(sample: bytes) -> str:
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith(codecs.BOM_UTF16_LE) or sample.startswith(codecs.BOM_UTF16_BE):
        return "utf-16"
    if b"\x00" in sample:
        raise ValueError("Binary file refused: NUL byte detected")
    return "utf-8"


def _decode_text(data: bytes, encoding: str, *, allow_incomplete_tail: bool) -> str:
    try:
        return data.decode(encoding, errors="strict")
    except UnicodeDecodeError as exc:
        if allow_incomplete_tail and exc.end == len(data):
            return data[: exc.start].decode(encoding, errors="strict")
        raise


class TianChengService(DurableRuntime):
    def __init__(
        self,
        workspace: str | Path,
        audit_directory: str | Path | None,
        *,
        allow_exec: bool = False,
        passthrough_env: Sequence[str] = (),
        execution_environment: Mapping[str, object] | None = None,
        environment_runtime: RoutingRuntime | None = None,
        allow_external_grants: bool = False,
        interactive_timeout_seconds: int = DEFAULT_INTERACTIVE_TIMEOUT_SECONDS,
        enable_jobs: bool = True,
        access_policy_path: str | Path | None = None,
        access_policy: AccessPolicy | None = None,
        agent_source_policy: AgentSourcePolicy | None = None,
        agent_source_policy_path: str | Path | None = None,
        agent_catalog_path: str | Path | None = None,
        enable_agent_catalog: bool = True,
        allow_policy_hot_reload: bool = False,
        agent_profile_config_path: str | Path | None = None,
        agent_env_file: str | Path | None = None,
        pi_cli_entry: str | Path | None = None,
        agent_proxy_environment: Mapping[str, str] | None = None,
        agent_proxy_mode: str | None = None,
        command_policy_path: str | Path | None = None,
        command_policy: CommandPolicy | None = None,
        media_config: dict[str, Any] | None = None,
        persistence_config: dict[str, Any] | None = None,
        runtime_state_directory: str | Path | None = None,
        observability_config: dict[str, Any] | None = None,
    ) -> None:
        self.capture_settings = CaptureSettings.parse(observability_config)
        self.jail = WorkspaceJail(workspace, create=True)
        capture_root = self.capture_settings.root(Path(__file__).resolve().parents[2])
        # Explicit unsafe configuration fails before workers start. Disk/ACL
        # failures during writer activation remain isolated observation faults.
        self.execution_record_root = (validate_root(capture_root, self.jail.root)
                                      if self.capture_settings.mode != 'off'
                                      else capture_root.resolve(strict=False))
        self.execution_store: ExecutionStore | None = None
        self.execution_sink: EventSink | None = None
        self._owns_execution_store = True
        self.access_policy_path = Path(access_policy_path) if access_policy_path else (
            Path(__file__).resolve().parents[2] / "config" / "access-policy.json"
        )
        self._access_policy_is_default = access_policy_path is None
        policy_location = self.access_policy_path.resolve(strict=False)
        if policy_location == self.jail.root or self.jail.root in policy_location.parents:
            raise ValueError("Access policy must be stored outside the workspace")
        if access_policy is not None:
            self.access_policy = access_policy
        else:
            self.access_policy = self._load_access_policy()
        if audit_directory is None:
            self.audit = _NullAudit()
            self.audit_directory = Path(__file__).resolve().parents[2] / "logs"
        else:
            audit_path = Path(audit_directory).resolve()
            if self.jail.root == audit_path or self.jail.root in audit_path.parents:
                raise ValueError("Audit directory must be outside the workspace")
            self.audit = AuditLogger(audit_path)
            self.audit_directory = audit_path
        self.allow_exec = allow_exec
        self.media_settings = MediaSettings.parse(media_config)
        budget = self.media_settings.image_limits
        self.media = MediaStore(ttl=budget.result_ttl_seconds, max_items=budget.cache_items,
                                max_bytes=budget.cache_bytes)
        self.artifacts = ArtifactStore()
        self.command_policy = command_policy or CommandPolicy.load(
            Path(command_policy_path) if command_policy_path else
            Path(__file__).resolve().parents[2] / "config/command-policy.local.json",
            self.jail.root,
        )
        self.allow_policy_hot_reload = bool(allow_policy_hot_reload)
        self._policy_changes: dict[str, dict[str, Any]] = {}
        self._policy_change_lock = threading.Lock()
        self.interactive_timeout_seconds = _bounded_int(
            interactive_timeout_seconds,
            minimum=1,
            maximum=MAX_INTERACTIVE_TIMEOUT_SECONDS,
            label="interactive_timeout_seconds",
        )
        self.external_grants = ExternalGrantManager(
            self.jail.root,
            enabled=allow_external_grants,
            access_policy=self.access_policy,
        )
        self.passthrough_env = self._validate_passthrough_env(passthrough_env)
        policy_document = EnvironmentPolicy.parse(dict(execution_environment or {})).document()
        policy_document["allow"] = list(validate_names([*policy_document["allow"], *self.passthrough_env]))
        self.execution_environment = EnvironmentPolicy.parse(policy_document)
        self._environment_loaded_at = datetime.now(UTC).isoformat()
        self.environment_runtime = environment_runtime or RoutingRuntime(
            RoutingPolicy(), user_lookup=self._windows_user_profile_credential)
        self._agent_proxy_environment = dict(agent_proxy_environment or {})
        self.agent_proxy_mode = (
            agent_proxy_mode
            if agent_proxy_mode is not None
            else ("always" if self._agent_proxy_environment else "off")
        )
        if self.agent_proxy_mode not in {"off", "selective", "always"}:
            raise ValueError("agent_proxy_mode must be off, selective, or always")
        self.git_executable = shutil.which("git")
        self.rg_executable = shutil.which("rg")
        if self.rg_executable:
            resolved_rg = Path(self.rg_executable).resolve()
            try:
                resolved_rg.relative_to(self.jail.root)
            except ValueError:
                self.rg_executable = str(resolved_rg)
            else:
                raise WorkspaceSecurityError("Refusing ripgrep executable from inside workspace")
        self._pi_cli_entry = pi_cli_entry
        self._exec_commands = self._discover_exec_commands() if allow_exec else {}
        # Keep fixed-template Agent discovery independent of ordinary commands.
        self._ordinary_exec_commands = self.command_policy.resolve(self._exec_commands, self.jail.root) if allow_exec else {}
        self._agent_only_commands = (
            self._discover_agent_only_commands() if allow_exec else {}
        )
        self._entry_digests = {  # pinned at startup; a changed entry file is refused
            command: hashlib.sha256(Path(prefix[-1]).read_bytes()).digest()
            for command, prefix in self._agent_only_commands.items()
            if command in entry_pinned_commands()
        }
        project_root = Path(__file__).resolve().parents[2]
        self._init_agent_profiles(agent_profile_config_path, agent_env_file)
        self.agent_source_policy_path = (
            Path(agent_source_policy_path)
            if agent_source_policy_path is not None
            else project_root / "config" / "agent-sources.json"
        )
        self.agent_catalog: AgentCatalog | None = None
        if enable_agent_catalog:
            if agent_source_policy is None:
                source_policy_location = self.agent_source_policy_path.resolve(
                    strict=False
                )
                if (
                    source_policy_location == self.jail.root
                    or self.jail.root in source_policy_location.parents
                ):
                    raise ValueError(
                        "Agent source policy must be stored outside the workspace"
                    )
                self.agent_source_policy = AgentSourcePolicy.load(
                    self.agent_source_policy_path
                )
            else:
                self.agent_source_policy = agent_source_policy
            catalog_location = Path(agent_catalog_path) if agent_catalog_path else (
                project_root / "state" / "agent-catalog.sqlite3"
            )
            self.agent_catalog = AgentCatalog(catalog_location, self.jail.root)
        else:
            self.agent_source_policy = AgentSourcePolicy.empty()
        self._audit_health_lock = threading.Lock()
        self._audit_failure_count = 0
        self._audit_last_error_type: str | None = None
        self.processes = ProcessManager(persist=self._persist_process,
                                        report_callback_error=self._report_process_callback_error)
        self._init_durability(persistence_config,runtime_state_directory)
        if self.runtime_store is not None:
            self.media.persist=self._save_runtime_media
            self.media.restore=self._load_runtime_media
            self.artifacts.persist=self._save_runtime_artifact
            self.artifacts.restore=self._load_runtime_artifact
        self._init_agent_runtime()
        self.jobs: JobManager | None = (JobManager(store=self.runtime_store,
            snapshot=self._runtime_job_snapshot,authorize_history=self._authorize_runtime_result)
            if enable_jobs else None)
        self._grant_reaper_stop = threading.Event()
        self._grant_reaper: threading.Thread | None = None
        if self.external_grants.enabled and self.jobs is not None:
            self._grant_reaper = threading.Thread(target=self._grant_reaper_loop, name="tiancheng-grant-reaper", daemon=True)
            self._grant_reaper.start()

        if self.capture_settings.mode != 'off':
            self.execution_store = ExecutionStore(self.execution_record_root, self.capture_settings,  # joins the tc run
                workspace=self.jail.root, producer_origin='mcp', run_id=run_from_environment())
            self.execution_sink = EventSink(self.execution_store)

    def _init_agent_profiles(self, agent_profile_config_path, agent_env_file):
        profile_definitions = None
        inherit_default_profiles = True
        if agent_profile_config_path is not None:
            profile_config_location = self._server_owned_config_path(
                agent_profile_config_path, "Agent profile config"
            )
            if profile_config_location.exists():
                profile_config = load_agent_profile_definitions(
                    profile_config_location
                )
                profile_definitions = profile_config.profiles
                inherit_default_profiles = profile_config.inherit_defaults
        self.agent_profiles = AgentProfileRegistry(
            {**self._exec_commands, **self._agent_only_commands},
            profile_definitions=profile_definitions,
            inherit_default_profiles=inherit_default_profiles,
        )
        declared_profiles = {d["name"] for d in (profile_definitions or ())}
        if inherit_default_profiles:
            declared_profiles.update(default_profile_names())
        if self.environment_runtime.unknown_profiles(declared_profiles):
            raise ValueError("Environment routing targets an unregistered Agent profile")
        for profile_name in self.agent_profiles.names():
            credential_env = self.agent_profiles.get(profile_name).credential_env
            if credential_env is not None:
                self._validate_passthrough_env((credential_env,))
        self._environment_credential_names = tuple(sorted({
            *[r.name for r in self.environment_runtime.policy.rules],
            *[self.agent_profiles.get(name).credential_env for name in self.agent_profiles.names()
              if self.agent_profiles.get(name).credential_env is not None],
            *[definition["credential_env"] for definition in (profile_definitions or ())
              if definition.get("credential_env") is not None],
        }))
        for name in self._environment_credential_names:
            self._validate_passthrough_env((name,))
        self._agent_credentials = self._load_agent_credentials(agent_env_file)

    @property
    def _agent_sessions(self):
        return self.agent_sessions.cache.sessions

    @property
    def _agent_lock(self):
        return self.agent_sessions.cache.lock

    def _init_agent_runtime(self):  # Keep facade instrumentation hooks in injected callbacks.
        cache = AgentSessionCache()
        self.agent_sessions = AgentSessions(AgentSessionsDependencies(
            agent_working_directory=lambda *a, **kw: self._agent_working_directory(*a, **kw),
            authorize_agent_runtime_home=lambda *a, **kw: self._authorize_agent_runtime_home(*a, **kw),
            authorize_agent_cwd=lambda *a, **kw: self._authorize_agent_cwd(*a, **kw),
            authorize_host_shell_session=lambda *a, **kw: self._authorize_host_shell_session(*a, **kw),
            load_runtime_session=lambda *a, **kw: self._load_runtime_session(*a, **kw),
            prepare_agent_options=lambda *a, **kw: self._prepare_agent_options(*a, **kw),
            refresh_agent_run=lambda *a, **kw: self._refresh_agent_run(*a, **kw),
            require_agent_catalog=lambda *a, **kw: self._require_agent_catalog(*a, **kw),
            save_runtime_session=lambda *a, **kw: self._save_runtime_session(*a, **kw),
            session_proxy_enabled=lambda *a, **kw: self._session_proxy_enabled(*a, **kw),
            profiles=lambda: self.agent_profiles,
            source_policy=lambda: self.agent_source_policy,
            processes=self.processes,
            store=lambda: self.runtime_store,
        ), cache)
        self.agent_run_starter = AgentRunStarter(AgentRunStarterDependencies(
            agent_commands=lambda: self._agent_only_commands,
            agent_outcomes=lambda *a, **kw: self._agent_outcomes(*a, **kw),
            agent_working_directory=lambda *a, **kw: self._agent_working_directory(*a, **kw),
            authorize_agent_runtime_home=lambda *a, **kw: self._authorize_agent_runtime_home(*a, **kw),
            authorize_host_shell_session=lambda *a, **kw: self._authorize_host_shell_session(*a, **kw),
            check_runtime_session_directory=lambda *a, **kw: self._check_runtime_session_directory(*a, **kw),
            discover_agent_only_commands=lambda *a, **kw: self._discover_agent_only_commands(*a, **kw),
            evict_agent_session_cache_locked=lambda *a, **kw: self._evict_agent_session_cache_locked(*a, **kw),
            exec_commands=lambda: self._exec_commands,
            execution_environment=lambda *a, **kw: self._execution_environment(*a, **kw),
            flush_manual_protocol=lambda *a, **kw: self._flush_manual_protocol(*a, **kw),
            get_agent_session=lambda *a, **kw: self._get_agent_session(*a, **kw),
            entry_digest=lambda command: self._entry_digests.get(command),
            prepare_agent_options=lambda *a, **kw: self._prepare_agent_options(*a, **kw),
            reauthorize_attached_session=lambda *a, **kw: self._reauthorize_attached_session(*a, **kw),
            refresh_agent_run=lambda *a, **kw: self._refresh_agent_run(*a, **kw),
            runtime_launch_failed=lambda *a, **kw: self._runtime_launch_failed(*a, **kw),
            runtime_profile_signature=lambda *a, **kw: self._runtime_profile_signature(*a, **kw),
            runtime_scope=lambda *a, **kw: self._runtime_scope(*a, **kw),
            runtime_try=lambda *a, **kw: self._runtime_try(*a, **kw),
            save_runtime_run=lambda *a, **kw: self._save_runtime_run(*a, **kw),
            start_managed_process_prepared=lambda *a, **kw: self._start_managed_process_prepared(*a, **kw),
            profiles=lambda: self.agent_profiles,
            agent_run_inspect=lambda *a, **kw: self.agent_run_inspect(*a, **kw),
            audited=lambda *a, **kw: self.audited(*a, **kw),
            sink=lambda: self.execution_sink,
            processes=self.processes,
            store=lambda: self.runtime_store,
        ), cache)
        self.agent_run_refresh = AgentRunRefresher(AgentRunRefresherDependencies(
            authorize_runtime_result=lambda *a, **kw: self._authorize_runtime_result(*a, **kw),
            flush_manual_protocol=lambda *a, **kw: self._flush_manual_protocol(*a, **kw),
            process_output=lambda *a, **kw: self._process_output(*a, **kw),
            runtime_try=lambda *a, **kw: self._runtime_try(*a, **kw),
            save_runtime_run=lambda *a, **kw: self._save_runtime_run(*a, **kw),
            mark_conversation=lambda session: self.agent_sessions.mark_conversation(session),
            profiles=lambda: self.agent_profiles,
            processes=self.processes,
        ))
        self.agent_run_queries = AgentRunQueries(AgentRunQueriesDependencies(
            agent_run_payload=lambda *a, **kw: self._agent_run_payload(*a, **kw),
            authorize_runtime_result=lambda *a, **kw: self._authorize_runtime_result(*a, **kw),
            get_agent_session=lambda *a, **kw: self._get_agent_session(*a, **kw),
            load_runtime_run=lambda *a, **kw: self._load_runtime_run(*a, **kw),
            refresh_agent_run=lambda *a, **kw: self._refresh_agent_run(*a, **kw),
            processes=self.processes,
            store=lambda: self.runtime_store,
        ))
        self.agent_approval_runtime = AgentApprovals(AgentApprovalsDependencies(
            agent_working_directory=lambda *a, **kw: self._agent_working_directory(*a, **kw),
            append_agent_event=lambda *a, **kw: self._append_agent_event(*a, **kw),
            get_agent_run=lambda *a, **kw: self._get_agent_run(*a, **kw),
            reauthorize_attached_session=lambda *a, **kw: self._reauthorize_attached_session(*a, **kw),
            refresh_agent_run=lambda *a, **kw: self._refresh_agent_run(*a, **kw),
            processes=self.processes,
        ))

    def _load_access_policy(self) -> AccessPolicy:
        try:
            return AccessPolicy.load(self.access_policy_path, self.jail.root)
        except AccessPolicyError as exc:
            # The default policy is machine-specific (normally rooted at
            # the configured workspace). A caller may intentionally use a temporary or
            # alternate workspace for tests/development.  In that case a
            # policy whose root does not match must not expose its external
            # rules; fall back to the jail-only policy.  Explicit policy paths
            # still fail closed so configuration mistakes are visible.
            if self._access_policy_is_default and str(exc) == (
                "Policy must contain an enabled workspace root rule"
            ):
                return AccessPolicy.default(self.jail.root)
            raise

    def _server_owned_config_path(self, path: str | Path, label: str) -> Path:
        location = Path(path).resolve(strict=False)
        if location == self.jail.root or self.jail.root in location.parents:
            raise ValueError(f"{label} must be stored outside the workspace")
        return location

    def _load_agent_credentials(self, path: str | Path | None) -> dict[str, str]:
        """Read only profile-declared credentials from a local dotenv file."""

        selected = {
            profile.credential_env
            for profile in (
                self.agent_profiles.get(name) for name in self.agent_profiles.names()
            )
            if profile.credential_env is not None
            and not self.environment_runtime.has_rule(profile.credential_env)
            and "dotenv" in self.environment_runtime.policy.credential_sources
        }
        if selected:
            sources = self.environment_runtime.policy.credential_sources
            earlier = sources[:sources.index("dotenv")]
            selected = {name for name in selected if self.environment_runtime.resolve(
                name, earlier, dotenv={})[0] is None}
        if path is None or not selected:
            return {}
        location = self._server_owned_config_path(path, "Agent environment file")
        if not location.exists():
            return {}
        if not location.is_file():
            raise ValueError("Agent environment file must be a regular file")
        values: dict[str, str] = {}
        selected_casefold = {name.casefold(): name for name in selected}
        for line_number, line in enumerate(
            location.read_text(encoding="utf-8-sig").splitlines(), start=1
        ):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = re.fullmatch(
                r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*", line
            )
            if match is None:
                continue
            configured_name = selected_casefold.get(match.group(1).casefold())
            if configured_name is None:
                continue
            if configured_name in values:
                raise ValueError(
                    f"Duplicate profile credential in agent environment file at line {line_number}"
                )
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if "\x00" in value:
                raise ValueError("Profile credential cannot contain NUL")
            values[configured_name] = value
        return values

    def _grant_reaper_loop(self) -> None:
        while not self._grant_reaper_stop.wait(0.25):
            for grant_id in self.external_grants.expire():
                if self.jobs is not None:
                    self.jobs.cancel_for_grant(grant_id, "grant expired or static policy denied")

    @staticmethod
    def _check_cancelled() -> None:
        event = current_cancel_event()
        if event is not None and event.is_set():
            raise JobCancelled("Job cancelled")

    @staticmethod
    def _cancel_event() -> threading.Event | None:
        return current_cancel_event()

    @staticmethod
    def _validate_passthrough_env(names: Sequence[str]) -> tuple[str, ...]:
        return validate_names(names)

    def _observe_execution(self, method: str, *args, **kwargs):
        """An observation failure must never change the business operation."""
        try:
            return getattr(self.execution_sink, method)(*args, **kwargs)
        except Exception as exc:
            try:
                self.execution_store.note_failure(type(exc).__name__)
            except Exception:
                pass
            return None

    def audited(
        self,
        tool: str,
        relative_path: str | None,
        operation: Callable[[], _T],
        *, observation: OperationContext | None = None,
    ) -> _T:
        sink = self.execution_sink
        context = observation or CURRENT_OPERATION.get()
        owns_invocation = observation is None and context is None
        if context is None and sink is not None:
            context = self._observe_execution('begin_invocation', tool,
                {'scope': 'workspace', 'path': relative_path})
            if context is None:
                # Keep the invocation binding even when its first event failed.
                # Direct entrypoints use this binding to avoid recursive wrapping.
                context = OperationContext(sink.store.producer_id, uuid.uuid4().hex,
                    uuid.uuid4().hex, tool=tool, capture_mode=sink.settings.mode)
        if context is not None and current_job_id() is not None:
            context = replace(context, resources={**context.resources, 'job_id': current_job_id()})
        token = CURRENT_OPERATION.set(context)
        try:
            return self._audited_operation(tool, relative_path, operation, context, owns_invocation)
        finally:
            CURRENT_OPERATION.reset(token)

    def _audited_operation(
        self, tool: str, relative_path: str | None, operation: Callable[[], _T],
        context: OperationContext | None, owns_invocation: bool,
    ) -> _T:
        started = time.perf_counter()
        job_id = current_job_id()
        if context is not None and self.execution_sink is not None:
            self._observe_execution('emit', context, 'tool', 'started')
        try:
            result = operation()
        except Exception as exc:
            if context is not None and self.execution_sink is not None:
                self._observe_execution('finish_detail', context)
                outcome = ('cancelled' if isinstance(exc, JobCancelled) else
                           'denied' if isinstance(exc, PermissionError) else 'failed')
                self._observe_execution('emit', context, 'tool', outcome if outcome != 'denied' else 'denied',
                                         operation_outcome=outcome)
                if owns_invocation:
                    self._observe_execution('emit', context, 'tool', 'response_failed', invocation_outcome='error',
                                             operation_outcome=outcome)
            self._record_audit_safely(
                tool=tool,
                relative_path=relative_path,
                success=False,
                duration_ms=(time.perf_counter() - started) * 1000,
                error_type=type(exc).__name__,
                job_id=job_id,
                state="cancelled" if isinstance(exc, JobCancelled) else "failed",
            )
            raise
        output_truncated = result.get("output_truncated") if isinstance(result, dict) else None
        media_metadata = None
        if tool in {'read_image', 'external_read_image', 'media_result', 'export_file',
                    'external_export_file', 'import_attachment'}:
            media_metadata = result.get('media') if isinstance(result, dict) else getattr(result, 'structured_content', None)
        if tool == 'read_exported_resource' and isinstance(result, bytes):
            media_metadata = {'source_bytes': len(result), 'source_sha256': hashlib.sha256(result).hexdigest()}
        self._record_audit_safely(
            tool=tool,
            relative_path=relative_path,
            success=True,
            duration_ms=(time.perf_counter() - started) * 1000,
            job_id=job_id,
            state="succeeded",
            output_truncated=output_truncated if isinstance(output_truncated, bool) else None,
            **({'media_metadata': media_metadata} if media_metadata is not None else {}),
        )
        if context is not None and self.execution_sink is not None:
            facts = result if isinstance(result, dict) else {}
            outcome = self._observed_outcome(facts)
            self._observe_execution('finish_detail', context)
            self._observe_execution('emit', context, 'tool', 'completed', facts, operation_outcome=outcome)
            if owns_invocation:
                self._observe_execution('emit', context, 'tool', 'response_delivered',
                                         invocation_outcome='returned', operation_outcome=outcome)
        return result

    @staticmethod
    def _observed_outcome(result: Mapping[str, Any]) -> str:
        if result.get('cancelled'):
            return 'cancelled'
        if result.get('timeout'):
            return 'timed_out'
        if type(result.get('exit_code')) is int and result['exit_code'] != 0:
            return 'failed'
        return 'succeeded'

    def _record_audit_safely(self, **event: Any) -> None:
        """Keep audit I/O failures from changing the tool's business result."""

        try:
            self.audit.record(**event)
        except Exception as exc:  # noqa: BLE001 - audit failures are deliberately isolated
            with self._audit_health_lock:
                self._audit_failure_count = min(self._audit_failure_count + 1, 2**63 - 1)
                self._audit_last_error_type = type(exc).__name__[:100]
            try:
                print(f"WARNING: audit record failed ({type(exc).__name__})", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def _audit_health(self) -> dict[str, Any]:
        with self._audit_health_lock:
            return {"failure_count": self._audit_failure_count, "last_error_type": self._audit_last_error_type}

    def run_with_fallback(
        self,
        tool: str,
        relative_path: str | None,
        operation: Callable[[], _T],
        *,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        idempotency_fingerprint: str | None = None,
    ) -> _T | dict[str, Any]:
        """Run every tool behind a short wait; return a job handle if it overruns."""

        sink = self.execution_sink
        if sink is None:
            return self._run_with_fallback(tool, relative_path, operation, metadata=metadata,
                idempotency_key=idempotency_key, idempotency_fingerprint=idempotency_fingerprint)
        context = self._observe_execution('begin_invocation', tool,
            {'scope': 'workspace', 'path': relative_path})
        if context is None:
            context = OperationContext(sink.store.producer_id, uuid.uuid4().hex,
                uuid.uuid4().hex, tool=tool, capture_mode=sink.settings.mode)
        token = CURRENT_OPERATION.set(context)
        try:
            result = self._run_with_fallback(tool, relative_path, operation, metadata=metadata,
                idempotency_key=idempotency_key, idempotency_fingerprint=idempotency_fingerprint)
            response_context = CURRENT_OPERATION.get() or context
            facts = result if isinstance(result, dict) else {}
            background = facts.get('execution') == 'background'
            self._observe_execution('emit', response_context, 'tool', 'handoff' if background else 'response_delivered',
                      invocation_outcome='returned',
                      operation_outcome='pending' if background else 'unknown')
            return result
        except Exception as exc:
            self._observe_execution('emit', CURRENT_OPERATION.get() or context, 'tool', 'response_failed',
                      invocation_outcome='error', operation_outcome='unknown')
            raise
        finally:
            CURRENT_OPERATION.reset(token)

    def _observe_job(self, record: Any, phase: str) -> None:
        sink = self.execution_sink
        context = record.observation_context
        if sink is None or context is None:
            return
        context = replace(context, resources={**context.resources, 'job_id': record.job_id})
        facts = {'state': record.state, 'cancel_requested': record.cancel_requested}
        outcome = 'pending'
        if phase in ('completed', 'cancelled', 'expired'):
            outcome = ('cancelled' if record.state in ('cancelled', 'expired') else
                       'denied' if isinstance(record.exception, PermissionError) else
                       'failed' if record.state == 'failed' else self._observed_outcome(
                           record.result if isinstance(record.result, dict) else {}))
        self._observe_execution('emit', context, 'job', phase, facts, operation_outcome=outcome)

    def _run_with_fallback(
        self, tool: str, relative_path: str | None, operation: Callable[[], _T], *,
        metadata: dict[str, Any] | None = None, idempotency_key: str | None = None,
        idempotency_fingerprint: str | None = None,
    ) -> _T | dict[str, Any]:

        # Job control and grant lifecycle calls must remain immediately usable
        # even when all background workers are busy.
        if tool in {
            "job_status",
            "job_result",
            "job_cancel",
            "job_list",
            "external_grant_status",
            "revoke_external_access",
            "external_access_cancel",
        } or tool in _LIGHTWEIGHT_TOOLS:
            return self.audited(tool, relative_path, operation)

        if self.jobs is None:
            return self.audited(tool, relative_path, operation)
        context = CURRENT_OPERATION.get()
        runtime_scope=self._runtime_scope(relative_path,metadata,operation=tool)
        record = self.jobs.submit(
            tool,
            lambda _cancel_event: self._run_runtime_operation(runtime_scope,
                lambda:self.audited(tool,relative_path,operation,observation=context)),
            metadata=metadata,
            idempotency_key=idempotency_key,
            idempotency_fingerprint=idempotency_fingerprint,
            observation_context=context,
            observer=self._observe_job if self.execution_sink is not None else None,
            result_scope=runtime_scope,
        )
        if context is not None:
            original = record.observation_context
            response_context = replace(context, resources={**context.resources, 'job_id': record.job_id})
            if original is not None and original is not context:
                response_context = replace(response_context, operation_id=original.operation_id,
                                           origin_invocation_id=original.invocation_id)
                self._observe_execution('emit', response_context, 'job', 'reused')
            CURRENT_OPERATION.set(response_context)
        completed = record.done.wait(timeout=self.interactive_timeout_seconds)
        if completed:
            if record.exception is not None:
                raise record.exception
            if record.historical and record.result_availability!='available':
                raise RuntimeError('Historical result is unavailable; original task was not re-executed')
            result = record.result
            if record.historical and record.result_projection.get('redacted') and isinstance(result,dict):
                result={**result,'historical':True,'result_projection':record.result_projection}
            if record.persistence_error and isinstance(result,dict):
                result={**result,'persistence_error':record.persistence_error}
        else:
            result = {'execution': 'background', 'job_id': record.job_id, 'state': record.state,
                      'operation': record.operation,
                      'message': 'Request exceeded the interactive budget; use job_status/job_result to continue.'}
        if not completed:
            self._record_audit_safely(
                tool=tool,
                relative_path=relative_path,
                success=True,
                duration_ms=self.interactive_timeout_seconds * 1000,
                job_id=record.job_id,
                state=record.state,
                reason="automatically continued as background job",
            )
        return result

    def job_status(self, job_id: str) -> dict[str, Any]:
        if self.jobs is None:
            raise RuntimeError("Job manager is disabled for this service instance")
        return self.jobs.status(job_id)

    def job_result(
        self,
        job_id: str,
        *,
        cursor: int = 0,
        max_items: int = 100,
        max_bytes: int = DEFAULT_COMMAND_OUTPUT_BYTES,
    ) -> dict[str, Any]:
        cursor = _bounded_int(cursor, minimum=0, maximum=1_000_000, label="cursor")
        max_items = _bounded_int(max_items, minimum=1, maximum=500, label="max_items")
        maximum = _bounded_int(
            max_bytes, minimum=1, maximum=MAX_COMMAND_OUTPUT_BYTES, label="max_bytes"
        )
        if self.jobs is None:
            raise RuntimeError("Job manager is disabled for this service instance")
        payload = self.jobs.result(job_id)
        if not payload.get("ready"):
            return payload
        value = payload.get("result")
        if isinstance(value, list):
            payload = {
                **payload,
                "result": value[cursor : cursor + max_items],
                "cursor": cursor,
                "next_cursor": cursor + max_items if cursor + max_items < len(value) else None,
            }
            value = payload["result"]
        elif isinstance(value, dict):
            list_key = next(
                (key for key, item in value.items() if isinstance(item, list)),
                None,
            )
            if list_key is not None:
                items = value[list_key]
                payload = {
                    **payload,
                    "result": {
                        **value,
                        list_key: items[cursor : cursor + max_items],
                    },
                    "cursor": cursor,
                    "next_cursor": cursor + max_items if cursor + max_items < len(items) else None,
                    "items_key": list_key,
                }
                value = payload["result"]
        encoded = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
        if len(encoded) <= maximum:
            return payload
        return {
            "job_id": job_id,
            "state": payload.get("state"),
            "ready": True,
            "result_truncated": True,
            "result_bytes": len(encoded),
            "max_bytes": maximum,
            "message": "Job result exceeds max_bytes; use a narrower operation or add paging.",
        }

    def job_cancel(self, job_id: str, reason: str = "") -> dict[str, Any]:
        if self.jobs is None:
            raise RuntimeError("Job manager is disabled for this service instance")
        result = self.jobs.cancel(job_id, reason)
        self._record_audit_safely(
            tool="job_cancel",
            relative_path="<job>",
            success=True,
            duration_ms=0,
            job_id=job_id,
            state=result.get("state"),
            reason=reason or "cancelled by caller",
        )
        return result

    def job_list(self, include_finished: bool = True, limit: int = 50) -> dict[str, Any]:
        if self.jobs is None:
            raise RuntimeError("Job manager is disabled for this service instance")
        return self.jobs.list(include_finished=include_finished, limit=limit)

    def workspace_info(self) -> dict[str, Any]:
        return {
            "audit_health": self._audit_health(),
            "runtime_state_health": self.runtime_state_health(),
            "execution_record_health": (self.execution_store.health() if self.execution_store
                                        else {"mode": "off", "storage_available": False}),
            "workspace_root": str(self.jail.root),
            "server_version": __version__,
            "capabilities": {
                "file_operations": True,
                "native_images": self.media_settings.images,
                "file_exports": self.media_settings.exports,
                "attachment_imports": self.media_settings.attachment_mode != 'off',
                "recursive_listing": True,
                "glob": True,
                "text_search": True,
                "ripgrep_search": self.rg_executable is not None,
                "trash_delete": True,
                "local_git": self.git_executable is not None,
                "command_execution": self.allow_exec,
                "managed_processes": self.allow_exec,
                "local_agent_profiles": bool(self.agent_profiles.names()),
                "local_agent_catalog": self.agent_catalog is not None,
                "background_jobs": self.jobs is not None,
                "external_grants": self.external_grants.enabled,
                "access_policy_hot_reload": self.allow_policy_hot_reload,
            },
            "access_policy_reload_mode": (
                "hot" if self.allow_policy_hot_reload else "cold"
            ),
            "media": {**self.media_settings.document(), "configuration_role": "active",
                      "uri_scope": "service-instance", "result_ttl_seconds": 900},
            "command_execution_enabled": self.allow_exec,
            "command_execution_policy": (
                "guarded-development" if self.allow_exec else "disabled"
            ),
            "command_policy": self.command_policy.summary(self._ordinary_exec_commands, enabled=self.allow_exec),
            "explicit_env_passthrough_enabled": bool(self.execution_environment.allow),
            "execution_environment": {
                **self.execution_environment.summary(credential_names=self._environment_credential_names),
                "configuration_role": "active",
                "loaded_at": self._environment_loaded_at,
            },
            "environment_routing": {
                "configuration_role": "active", "loaded_at": self._environment_loaded_at,
                **self.environment_runtime.summary(include_rules=False),
            },
            "agent_proxy_mode": self.agent_proxy_mode,
            "agent_proxy_configured": bool(self._agent_proxy_environment),
            "available_exec_commands": (
                sorted(self._ordinary_exec_commands) if self.allow_exec else []
            ),
            "available_agent_profiles": list(self.agent_profiles.names()),
            "agent_profile_metadata": list(self.agent_profiles.profile_summaries()),
            "available_agent_providers": list(self.agent_profiles.providers()),
            "agent_sources": self.agent_source_policy.summary(),
            "git_available": self.git_executable is not None,
            "ripgrep_available": self.rg_executable is not None,
            "interactive_timeout_seconds": self.interactive_timeout_seconds,
            "access_policy": self.access_policy.summary(),
        }

    def agent_catalog_providers(self) -> dict[str, Any]:
        self._require_agent_catalog()
        runtime = {item["provider"]: item for item in self.agent_profiles.providers()}
        configured = {source.provider for source in self.agent_source_policy.sources if source.enabled}
        providers: list[dict[str, Any]] = []
        for provider in catalog_provider_ids():
            runtime_summary = runtime.get(provider)
            capabilities = (
                dict(runtime_summary["capabilities"])
                if runtime_summary
                else {
                    "create": False,
                    "attach": False,
                    "resume": False,
                    "discover": False,
                    "stream": False,
                    "cancel": False,
                    "steer": False,
                    "interaction": False,
                    "fork": False,
                }
            )
            capabilities["discover"] = True
            providers.append(
                {
                    "provider": provider,
                    "display_name": provider_display_name(provider),
                    "catalog_parser": True,
                    "source_configured": provider in configured,
                    "runtime_available": runtime_summary is not None,
                    "runtime_profiles": (
                        runtime_summary["profiles"] if runtime_summary else []
                    ),
                    "capabilities": capabilities,
                }
            )
        return {"providers": providers, "count": len(providers)}

    def agent_catalog_sources(self) -> dict[str, Any]:
        catalog = self._require_agent_catalog()
        sources = catalog.source_summaries(self.agent_source_policy)
        return {"sources": sources, "count": len(sources)}

    def agent_catalog_refresh(self, source_id: str) -> dict[str, Any]:
        catalog = self._require_agent_catalog()
        return catalog.refresh(
            self.agent_source_policy,
            source_id,
            cancel_event=current_cancel_event(),
        )

    def agent_catalog_list(
        self,
        provider: str = "",
        source_id: str = "",
        query: str = "",
        cursor: int = 0,
        limit: int = 50,
        max_bytes: int = 128 * 1024,
    ) -> dict[str, Any]:
        catalog = self._require_agent_catalog()
        page = catalog.list_records(
            self.agent_source_policy,
            provider=provider,
            source_id=source_id,
            query=query,
            cursor=cursor,
            limit=limit,
            max_bytes=max_bytes,
        )
        page["conversations"] = [
            self._decorate_agent_catalog_record(record)
            for record in page["conversations"]
        ]
        return page

    def agent_catalog_inspect(self, conversation_ref: str) -> dict[str, Any]:
        catalog = self._require_agent_catalog()
        return self._decorate_agent_catalog_record(
            catalog.inspect_record(self.agent_source_policy, conversation_ref)
        )

    def _catalog_cwd_scope(self, record: dict[str, Any]) -> tuple[str, str | None]:
        """Classify a recorded working directory against the current policy.

        A conversation can be resumed only where its original directory is
        still reachable: inside the workspace, or inside a whitelisted rule.
        The absolute path itself never reaches the caller.
        """

        if record.get("cwd") is not None:
            return "workspace", record["cwd"]
        raw = record.get("cwd_absolute")
        if not isinstance(raw, str) or not raw:
            return "unavailable", None
        try:
            decision = self.access_policy.explain(raw, "read")
        except (AccessPolicyError, WorkspaceSecurityError, ValueError):
            return "unavailable", None
        if not decision.allowed or decision.requires_approval:
            return "outside-policy", None
        if decision.rule_path is None or decision.rule_path == self.jail.root:
            return "unavailable", None
        return "access-policy", f"<policy>/{Path(raw).name}"

    def _decorate_agent_catalog_record(
        self, record: dict[str, Any]
    ) -> dict[str, Any]:
        resumable = False
        attachable = False
        for profile_name in self.agent_profiles.names():
            profile = self.agent_profiles.get(profile_name)
            if profile.provider != record["provider"]:
                continue
            adapter = self.agent_profiles.adapter_for_profile(profile)
            resumable = resumable or adapter.capabilities.resume
            attachable = attachable or adapter.capabilities.attach
        scope, display = self._catalog_cwd_scope(record)
        payload = {key: value for key, value in record.items() if key != "cwd_absolute"}
        return {
            **payload,
            "cwd": display,
            "cwd_scope": scope,
            "resumable": resumable,
            "attachable": attachable and scope in {"workspace", "access-policy"},
        }

    def _require_agent_catalog(self) -> AgentCatalog:
        if self.agent_catalog is None:
            raise RuntimeError("Agent catalog is disabled for this scoped service")
        return self.agent_catalog

    def access_policy_explain(self, path: str, operation: str = "read") -> dict[str, Any]:
        """Explain static policy matching without reading the target contents."""

        return self.access_policy.explain(path, operation).as_dict()

    def reload_access_policy(self) -> dict[str, Any]:
        """Atomically replace the in-memory policy after validating the full file."""

        if self.access_policy_path.resolve(strict=False) == self.jail.root or self.jail.root in self.access_policy_path.resolve(strict=False).parents:
            raise ValueError("Access policy must be stored outside the workspace")
        loaded = self._load_access_policy()
        with self.external_grants.policy_update():
            self.access_policy = loaded
            self.external_grants.access_policy = loaded
        if self.jobs is not None:
            for grant_id in self.external_grants.expire():
                self.jobs.cancel_for_grant(grant_id, "grant expired or static policy denied")
        revoked_runs = self.agent_sessions.stop_revoked_host_shell_runs()
        return {"reloaded": True, "revoked_host_shell_runs": revoked_runs, **loaded.summary(),
                "revoked_claude_runs": revoked_runs}  # deprecated-alias

    def _require_policy_hot_reload(self) -> None:
        if not self.allow_policy_hot_reload:
            raise PermissionError(
                "Access-policy hot reload is disabled; restart with "
                "--allow-policy-hot-reload or edit the policy locally"
            )

    def _validate_hot_reload_target(self, raw: str) -> Path:
        """Reject directories that must never be granted by a chat approval.

        The approval only means "the user agreed to expose this folder".  It
        must not be usable to hand over the server's own code, its policy and
        audit files, a whole drive, or a directory whose name says it holds
        credentials -- those turn one approval into permanent self-escalation.
        """

        candidate = _canonical_target(raw)
        if candidate.parent == candidate:
            raise PermissionError("A filesystem root cannot be whitelisted")
        if not candidate.is_dir():
            raise PermissionError("Only an existing directory can be whitelisted")
        project_root = Path(__file__).resolve().parents[2]
        protected = [project_root, self.audit_directory, self.access_policy_path.parent]
        if self.runtime_store is not None: protected.append(self.runtime_store.root)
        if self.execution_record_root is not None:
            protected.append(self.execution_record_root)
        for reserved in protected:
            reserved = Path(reserved).resolve(strict=False)
            if candidate == reserved or reserved in candidate.parents or candidate in reserved.parents:
                raise PermissionError(
                    "This directory holds the server's own code, policy, or logs "
                    "and cannot be whitelisted from chat"
                )
        if candidate in self.jail.root.parents:
            raise PermissionError(
                "A parent of the workspace cannot be whitelisted; it would shadow "
                "the workspace rule"
            )
        for name in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            value = os.environ.get(name)
            if not value:
                continue
            system_path = Path(value).resolve(strict=False)
            if candidate == system_path or system_path in candidate.parents:
                raise PermissionError("System directories cannot be whitelisted")
        for part in candidate.parts:
            if part.casefold() in _SENSITIVE_COMPONENTS:
                raise PermissionError(
                    f"Refusing a path that contains a sensitive component: {part!r}"
                )
        decision = self.access_policy.explain(candidate, "list")
        if decision.rule_path is not None and decision.mode == "deny":
            raise PermissionError(
                "An explicit deny rule covers this path and cannot be overridden"
            )
        return candidate

    def policy_change_request(
        self,
        paths: list[str],
        mode: str = "read",
        allow_exec: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        """Stage a whitelist change for the user to approve in conversation."""

        self._require_policy_hot_reload()
        if mode not in {"browse", "read", "write", "full"}:
            raise ValueError("mode must be browse, read, write, or full")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 16:
            raise ValueError("paths must be a list of 1-16 directories")
        if allow_exec and mode != "full":
            raise ValueError("allow_exec requires mode=full")
        targets = [self._validate_hot_reload_target(value) for value in paths]
        now = time.time()
        with self._policy_change_lock:
            self._policy_changes = {
                key: item
                for key, item in self._policy_changes.items()
                if item["expires_at"] > now
            }
            if len(self._policy_changes) >= 3:
                raise RuntimeError("Too many pending access-policy changes")
            request_id = uuid.uuid4().hex
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            challenge = (
                "".join(secrets.choice(alphabet) for _ in range(4))
                + "-"
                + "".join(secrets.choice(alphabet) for _ in range(4))
            )
            self._policy_changes[request_id] = {
                "request_id": request_id,
                "challenge": challenge,
                "paths": [str(target) for target in targets],
                "mode": mode,
                "allow_exec": bool(allow_exec),
                "note": str(note)[:500],
                "expires_at": now + 300,
                "attempts": 0,
            }
        return {
            "request_id": request_id,
            "challenge": challenge,
            "paths": [str(target) for target in targets],
            "mode": mode,
            "allow_exec": bool(allow_exec),
            "expires_at": iso_timestamp(now + 300),
            "status": "pending",
            "effect": (
                "On approval these directories are written into the access policy "
                "and take effect immediately, with no restart."
            ),
            "instructions": (
                "Show the user the exact paths and mode above and wait for an "
                "explicit reply. Only then submit request_id, challenge, and "
                "confirmation='批准'."
            ),
        }

    def policy_change_approve(
        self, request_id: str, challenge: str, confirmation: str = ""
    ) -> dict[str, Any]:
        self._require_policy_hot_reload()
        if confirmation != "批准":
            raise PermissionError(
                "Explicit user confirmation is required: confirmation must be '批准'"
            )
        now = time.time()
        with self._policy_change_lock:
            pending = self._policy_changes.get(request_id)
            if pending is None or pending["expires_at"] <= now:
                self._policy_changes.pop(request_id, None)
                raise PermissionError("Unknown or expired access-policy change request")
            pending["attempts"] += 1
            if pending["attempts"] > 5:
                self._policy_changes.pop(request_id, None)
                raise PermissionError("Too many approval attempts; request cancelled")
            if not hmac.compare_digest(str(challenge), str(pending["challenge"])):
                raise PermissionError("Invalid or mismatched approval challenge")
            self._policy_changes.pop(request_id, None)
        # Re-validate at approval time: the policy may have changed since the
        # request was staged.
        targets = [self._validate_hot_reload_target(value) for value in pending["paths"]]
        added = [
            AccessRule(
                target,
                pending["mode"],
                False,
                True,
                pending["allow_exec"],
                pending["note"],
            )
            for target in targets
        ]
        updated = self.access_policy.with_rules(added)
        saved = updated.save_atomic(self.access_policy_path)
        reloaded = self.reload_access_policy()
        return {
            "approved": True,
            "paths": [str(target) for target in targets],
            "mode": pending["mode"],
            "allow_exec": pending["allow_exec"],
            "effective_immediately": True,
            "backup": saved["backup"],
            **reloaded,
        }

    def policy_change_cancel(self, request_id: str) -> dict[str, Any]:
        self._require_policy_hot_reload()
        with self._policy_change_lock:
            removed = self._policy_changes.pop(request_id, None)
        return {"request_id": request_id, "cancelled": removed is not None}

    def policy_change_status(self) -> dict[str, Any]:
        self._require_policy_hot_reload()
        now = time.time()
        with self._policy_change_lock:
            pending = [
                {
                    "request_id": item["request_id"],
                    "paths": item["paths"],
                    "mode": item["mode"],
                    "allow_exec": item["allow_exec"],
                    "expires_at": iso_timestamp(item["expires_at"]),
                }
                for item in self._policy_changes.values()
                if item["expires_at"] > now
            ]
        return {"pending": pending, "count": len(pending)}

    def request_external_access(
        self, path: str, mode: str = "read", ttl_seconds: int = 600, reason: str = ""
    ) -> dict[str, object]:
        return self.external_grants.request(path, mode, ttl_seconds, reason)

    def approve_external_access(self, request_id: str, challenge: str, confirmation: str = "") -> dict[str, object]:
        return self.external_grants.approve(request_id, challenge, confirmation)

    def external_grant_status(self) -> dict[str, object]:
        return self.external_grants.status()

    def revoke_external_access(self, grant_id: str) -> dict[str, object]:
        result = self.external_grants.revoke(grant_id)
        if self.jobs is not None:
            result = {**result, "cancelled_jobs": self.jobs.cancel_for_grant(grant_id)}
        return result

    def cancel_external_access_request(self, request_id: str) -> dict[str, object]:
        return self.external_grants.cancel_request(request_id)

    def _external_service(self, grant_id: str, required_mode: str) -> TianChengService:
        _, grant = self.external_grants.resolve(
            grant_id, ".", required_mode=required_mode, must_exist=True, expect="directory"
        )
        def authorize(path: Path, operation: str) -> None:
            mode = "read" if operation == "list" else operation
            self.external_grants.resolve(
                grant_id, str(path), required_mode=mode, must_exist=False,
            )

        return self._scoped_service(
            AccessContext(grant.root, required_mode, lambda: self.access_policy, authorize),
            allow_exec=grant.mode == "exec",
        )

    def _scoped_service(self, context: AccessContext, *, allow_exec: bool = False) -> TianChengService:
        if self.runtime_store is not None:
            context=replace(context,protected_roots=(*context.protected_roots,self.runtime_store.root))
        if self.execution_record_root is not None:
            context = replace(context, protected_roots=(*context.protected_roots, self.execution_record_root))
        scoped = TianChengService(
            context.root, None, allow_exec=allow_exec,
            passthrough_env=self.passthrough_env,
            execution_environment=self.execution_environment.document(), enable_jobs=False,
            enable_agent_catalog=False, access_policy=AccessPolicy.default(context.root),
            command_policy=self.command_policy,
            observability_config={"mode": "off"},
        )
        scoped.execution_record_root = self.execution_record_root
        scoped.execution_store = self.execution_store
        scoped.execution_sink = self.execution_sink
        scoped._owns_execution_store = False
        scoped._environment_credential_names = self._environment_credential_names
        scoped.environment_runtime = self.environment_runtime
        scoped.jail = ContextJail(context)
        return scoped

    def _grant_relative_path(
        self, grant_id: str, path: str, required_mode: str, *,
        must_exist: bool = True, expect: str | None = None,
        allow_root: bool = True,
    ) -> str:
        resolved, grant = self.external_grants.resolve(
            grant_id, path, required_mode=required_mode, must_exist=must_exist,
            expect=expect, allow_root=allow_root,
        )
        return resolved.relative_to(grant.root).as_posix()

    def external_list_dir(self, grant_id: str, path: str = ".", depth: int = 1) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "read", expect="directory")
        return self._external_service(grant_id, "read").list_dir(relative, depth)

    def external_stat(self, grant_id: str, path: str) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "read")
        return self._external_service(grant_id, "read").stat(relative)

    def external_read_text(self, grant_id: str, path: str, start_line: int | None = None, end_line: int | None = None, max_bytes: int = DEFAULT_READ_BYTES) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "read", expect="file")
        return self._external_service(grant_id, "read").read_text(relative, start_line, end_line, max_bytes)

    def external_read_text_chunk(self, grant_id: str, path: str, offset_bytes: int = 0, max_bytes: int = DEFAULT_READ_BYTES) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "read", expect="file")
        return self._external_service(grant_id, "read").read_text_chunk(relative, offset_bytes, max_bytes)

    def external_write_text(self, grant_id: str, path: str, content: str, create_parents: bool = True, expected_sha256: str | None = None) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "write", must_exist=False, allow_root=False)
        return self._external_service(grant_id, "write").write_text(relative, content, create_parents, expected_sha256)

    def external_append_text(self, grant_id: str, path: str, content: str, create_parents: bool = True, expected_sha256: str | None = None) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "write", must_exist=False, allow_root=False)
        return self._external_service(grant_id, "write").append_text(relative, content, create_parents, expected_sha256)

    def external_mkdir(self, grant_id: str, path: str, parents: bool = True, exist_ok: bool = True) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "write", must_exist=False, allow_root=False)
        return self._external_service(grant_id, "write").mkdir(relative, parents, exist_ok)

    def external_move(self, grant_id: str, source: str, destination: str) -> dict[str, Any]:
        source_relative = self._grant_relative_path(grant_id, source, "write", allow_root=False)
        destination_relative = self._grant_relative_path(grant_id, destination, "write", must_exist=False, allow_root=False)
        return self._external_service(grant_id, "write").move(source_relative, destination_relative)

    def external_copy(self, grant_id: str, source: str, destination: str) -> dict[str, Any]:
        source_relative = self._grant_relative_path(grant_id, source, "read", allow_root=False)
        destination_relative = self._grant_relative_path(grant_id, destination, "write", must_exist=False, allow_root=False)
        return self._external_service(grant_id, "write").copy(source_relative, destination_relative)

    def external_delete(self, grant_id: str, path: str) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, path, "delete", allow_root=False)
        return self._external_service(grant_id, "delete").delete(relative)

    def external_glob(
        self, grant_id: str, pattern: str, max_results: int = 200, base_path: str = "."
    ) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, base_path, "read", expect="directory")
        return self._external_service(grant_id, "read").glob(pattern, max_results, relative)

    def external_search_text(
        self,
        grant_id: str,
        query: str,
        glob_pattern: str = "**/*",
        case_sensitive: bool = False,
        max_results: int = 100,
        max_scan_bytes: int = 32 * 1024 * 1024,
        include_hidden: bool = True,
        timeout_seconds: int = 30,
        base_path: str = ".",
        respect_gitignore: bool = False,
        include_internal: bool = True,
    ) -> dict[str, Any]:
        relative = self._grant_relative_path(grant_id, base_path, "read", expect="directory")
        return self._external_service(grant_id, "read").search_text(
            query, glob_pattern, case_sensitive, max_results, max_scan_bytes,
            include_hidden, respect_gitignore, include_internal, timeout_seconds, relative,
        )

    def external_run_command(self, grant_id: str, command: str, args: list[str] | None = None, cwd: str = ".", timeout_seconds: int = 60, max_output_bytes: int = DEFAULT_COMMAND_OUTPUT_BYTES) -> dict[str, Any]:
        scoped = self._external_service(grant_id, "exec")
        relative = self._grant_relative_path(grant_id, cwd, "exec", expect="directory")
        return scoped.run_command(command, args, relative, timeout_seconds, max_output_bytes)

    def _policy_scoped_service(self, path: str, operation: str) -> tuple["TianChengService", str]:
        """Build a short-lived service rooted at a static, non-approval rule."""

        decision = self.access_policy.authorize(path, operation)
        if decision.requires_approval:
            raise PermissionError(
                "This static rule requires approval; use external_access_request first"
            )
        if decision.rule_path is None or decision.rule_path == self.jail.root:
            raise PermissionError("Static policy does not grant external access for this path")
        root = decision.rule_path
        target = decision.path
        try:
            relative = target.relative_to(root).as_posix() or "."
        except ValueError as exc:
            raise WorkspaceSecurityError("Static policy path escaped its rule root") from exc
        scoped = self._scoped_service(
            AccessContext(root, operation, lambda: self.access_policy),
            allow_exec=operation == "exec" and decision.allow_exec,
        )
        return scoped, relative

    def _policy_scoped_pair(
        self, source: str, destination: str, operation: str, *, source_operation: str | None = None
    ) -> tuple["TianChengService", str, str]:
        source_decision = self.access_policy.authorize(source, source_operation or operation)
        destination_decision = self.access_policy.authorize(destination, operation)
        if source_decision.requires_approval or destination_decision.requires_approval:
            raise PermissionError(
                "This static rule requires approval; use external_access_request first"
            )
        if source_decision.rule_path is None or source_decision.rule_path != destination_decision.rule_path:
            source_rule = (
                "no matching rule"
                if source_decision.rule_path is None
                else f"{source_decision.mode} rule"
            )
            destination_rule = (
                "no matching rule"
                if destination_decision.rule_path is None
                else f"{destination_decision.mode} rule"
            )
            raise PermissionError(
                "Source and destination must share one compatible static policy rule "
                f"(source: {source_rule}; destination: {destination_rule})"
            )
        root = source_decision.rule_path
        if root == self.jail.root:
            raise PermissionError("Static policy does not grant external access for this path")
        try:
            source_relative = source_decision.path.relative_to(root).as_posix() or "."
            destination_relative = destination_decision.path.relative_to(root).as_posix() or "."
        except ValueError as exc:
            raise WorkspaceSecurityError("Static policy path escaped its rule root") from exc
        scoped = self._scoped_service(
            AccessContext(root, operation, lambda: self.access_policy),
        )
        return scoped, source_relative, destination_relative

    def policy_external_list_dir(self, path: str = ".", depth: int = 1) -> dict[str, Any]:
        # A browse rule exists only to reveal what sits directly under a
        # directory, so it never recurses regardless of the requested depth.
        decision = self.access_policy.explain(path, "list")
        browse_only = decision.mode == "browse"
        if browse_only:
            depth = 1
        scoped, relative = self._policy_scoped_service(path, "list")
        try:
            listing = scoped.list_dir(relative, depth)
        finally:
            scoped.shutdown()
        return {**listing, "policy_mode": decision.mode, "browse_only": browse_only}

    def policy_external_stat(self, path: str) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "read")
        try:
            return scoped.stat(relative)
        finally:
            scoped.shutdown()

    def policy_external_read_text(self, path: str, start_line: int | None = None, end_line: int | None = None, max_bytes: int = DEFAULT_READ_BYTES) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "read")
        try:
            return scoped.read_text(relative, start_line, end_line, max_bytes)
        finally:
            scoped.shutdown()

    def policy_external_read_text_chunk(self, path: str, offset_bytes: int = 0, max_bytes: int = DEFAULT_READ_BYTES) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "read")
        try:
            return scoped.read_text_chunk(relative, offset_bytes, max_bytes)
        finally:
            scoped.shutdown()

    def policy_external_write_text(self, path: str, content: str, create_parents: bool = True, expected_sha256: str | None = None) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "write")
        try:
            return scoped.write_text(relative, content, create_parents, expected_sha256)
        finally:
            scoped.shutdown()

    def policy_external_append_text(self, path: str, content: str, create_parents: bool = True, expected_sha256: str | None = None) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "write")
        try:
            return scoped.append_text(relative, content, create_parents, expected_sha256)
        finally:
            scoped.shutdown()

    def policy_external_mkdir(self, path: str, parents: bool = True, exist_ok: bool = True) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "write")
        try:
            return scoped.mkdir(relative, parents, exist_ok)
        finally:
            scoped.shutdown()

    def policy_external_move(self, source: str, destination: str) -> dict[str, Any]:
        scoped, source_relative, destination_relative = self._policy_scoped_pair(source, destination, "write")
        try:
            return scoped.move(source_relative, destination_relative)
        finally:
            scoped.shutdown()

    def policy_external_copy(self, source: str, destination: str) -> dict[str, Any]:
        scoped, source_relative, destination_relative = self._policy_scoped_pair(source, destination, "write", source_operation="read")
        try:
            return scoped.copy(source_relative, destination_relative)
        finally:
            scoped.shutdown()

    def policy_external_delete(self, path: str) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(path, "delete")
        try:
            return scoped.delete(relative)
        finally:
            scoped.shutdown()

    def policy_external_glob(self, pattern: str, max_results: int = 200, base_path: str = ".") -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(base_path, "read")
        try:
            return scoped.glob(pattern, max_results, relative)
        finally:
            scoped.shutdown()

    def policy_external_search_text(self, query: str, glob_pattern: str = "**/*", case_sensitive: bool = False, max_results: int = 100, max_scan_bytes: int = 32 * 1024 * 1024, include_hidden: bool = True, timeout_seconds: int = 30, base_path: str = ".", respect_gitignore: bool = False, include_internal: bool = True) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(base_path, "read")
        try:
            return scoped.search_text(query, glob_pattern, case_sensitive, max_results, max_scan_bytes, include_hidden, respect_gitignore, include_internal, timeout_seconds, relative)
        finally:
            scoped.shutdown()

    def policy_external_run_command(self, command: str, args: list[str] | None = None, cwd: str = ".", timeout_seconds: int = 60, max_output_bytes: int = DEFAULT_COMMAND_OUTPUT_BYTES) -> dict[str, Any]:
        scoped, relative = self._policy_scoped_service(cwd, "exec")
        try:
            return scoped.run_command(command, args, relative, timeout_seconds, max_output_bytes)
        finally:
            scoped.shutdown()

    def _metadata(self, path: Path) -> dict[str, Any]:
        stat_result = path.stat()
        if path.is_file():
            kind = "file"
            size: int | None = stat_result.st_size
        elif path.is_dir():
            kind = "directory"
            size = None
        else:
            kind = "other"
            size = None
        return {
            "path": self.jail.relative(path),
            "name": path.name or self.jail.root.name,
            "type": kind,
            "size": size,
            "modified_at": iso_timestamp(stat_result.st_mtime),
            "created_at": iso_timestamp(stat_result.st_ctime),
        }

    def list_dir(self, path: str = ".", depth: int = 1) -> dict[str, Any]:
        depth = _bounded_int(depth, minimum=1, maximum=MAX_LIST_DEPTH, label="depth")
        base = self.jail.resolve(path, must_exist=True, expect="directory")
        entries: list[dict[str, Any]] = []
        queue: list[tuple[Path, int]] = [(base, 1)]
        truncated = False
        while queue:
            self._check_cancelled()
            current, current_depth = queue.pop(0)
            try:
                # Do not materialize/sort an entire directory before applying
                # the result cap.  A pathological directory must remain
                # interruptible and bounded even when it contains millions of
                # entries.
                children: list[Path] = []
                iterator = current.iterdir()
                for child in iterator:
                    self._check_cancelled()
                    children.append(child)
                    if len(entries) + len(children) >= MAX_LIST_ENTRIES:
                        truncated = True
                        break
            except OSError as exc:
                raise OSError(f"Cannot list workspace directory: {self.jail.relative(current)}") from exc
            for child in children:
                self._check_cancelled()
                if len(entries) >= MAX_LIST_ENTRIES:
                    truncated = True
                    queue.clear()
                    break
                try:
                    checked = self.jail.resolve(
                        self.jail.relative(child), must_exist=True, allow_root=False
                    )
                    metadata = self._metadata(checked)
                    entries.append(metadata)
                    if checked.is_dir() and current_depth < depth:
                        queue.append((checked, current_depth + 1))
                except PermissionError:
                    continue
                except WorkspaceSecurityError:
                    stat_result = child.lstat()
                    entries.append(
                        {
                            "path": self.jail.relative(child),
                            "name": child.name,
                            "type": "reparse_point",
                            "size": None,
                            "modified_at": iso_timestamp(stat_result.st_mtime),
                        }
                    )
            if truncated:
                queue.clear()
        return {
            "path": self.jail.relative(base),
            "depth": depth,
            "entries": entries,
            "truncated": truncated,
            "max_entries": MAX_LIST_ENTRIES,
        }

    def stat(self, path: str) -> dict[str, Any]:
        checked = self.jail.resolve(path, must_exist=True)
        return self._metadata(checked)

    def hash_file(self, path: str, max_bytes: int = MAX_HASH_FILE_BYTES) -> dict[str, Any]:
        """Return a bounded SHA-256 digest for a workspace file."""

        maximum = _bounded_int(
            max_bytes, minimum=1, maximum=MAX_HASH_FILE_BYTES, label="max_bytes"
        )
        checked = self.jail.resolve(path, must_exist=True, expect="file")
        self._capture_runtime_sources([checked])
        size = checked.stat().st_size
        if size > maximum:
            raise ValueError(
                f"Hashing is limited to {maximum} bytes; file is {size} bytes"
            )
        digest = hashlib.sha256()
        with checked.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return {
            "path": self.jail.relative(checked),
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "max_bytes": maximum,
        }

    def _resolve_media_path(self, path: str, *, external: bool = False, grant_id: str | None = None) -> Path:
        if not external:
            return self.jail.resolve(path, must_exist=True, expect="file", operation="read")
        if not self.external_grants.enabled:
            raise PermissionError("External image reads are disabled")
        if grant_id is not None:
            resolved, _ = self.external_grants.resolve(grant_id, path, required_mode="read", expect="file")
            return resolved
        scoped, relative = self._policy_scoped_service(path, "read")
        try:
            return scoped.jail.resolve(relative, must_exist=True, expect="file", operation="read")
        finally:
            scoped.shutdown()

    def read_image(self, path: str, mode: ImageMode = 'preview', *, external: bool = False,
                   grant_id: str | None = None, timeout_seconds=None, max_source_bytes=None,
                   max_pixels=None, max_output_bytes=None, max_edge=None) -> dict[str, Any]:
        if not self.media_settings.images:
            raise PermissionError('Image reads are disabled in local media settings')
        limits = self.media_settings.image_limits.resolve(mode, timeout_seconds=timeout_seconds,
            max_source_bytes=max_source_bytes, max_pixels=max_pixels,
            max_output_bytes=max_output_bytes, max_edge=max_edge)
        authorize = lambda: self._resolve_media_path(path, external=external, grant_id=grant_id)
        checked = authorize()
        descriptor=self._runtime_source_descriptor(path,checked,external,grant_id)
        payload = decode_image(checked, mode, limits=limits, cancel=current_cancel_event())
        if authorize() != checked:
            raise ValueError("Media source changed during decoding")
        payload['metadata']['effective_limits'] = self.media_settings.image_limits.values(limits)
        return {**self.media.add(payload, authorize, limits=limits,descriptor=descriptor), 'media': payload['metadata']}

    def media_result(self, job_id: str):
        if self.jobs is None:
            raise RuntimeError("Job manager is disabled for this service instance")
        payload = self.jobs.result(job_id)
        from mcp.types import CallToolResult, TextContent
        if not payload.get('ready'):
            return CallToolResult(content=[TextContent(text='Image job pending')], structured_content=payload)
        value = payload.get('result')
        if payload.get('state') != 'succeeded' or not isinstance(value, dict):
            raise ValueError("Job has no completed media result")
        if 'media_id' in value:
            return self.media.response(value['media_id'])
        if 'artifact_id' in value:
            return self.artifacts.response(value['artifact_id'])
        raise ValueError("Job has no completed media result")

    def export_file(self, path: str, *, external: bool = False, grant_id: str | None = None) -> dict[str, Any]:
        if not self.media_settings.exports:
            raise PermissionError('File exports are disabled in local media settings')
        authorize=lambda: self._resolve_media_path(path,external=external,grant_id=grant_id)
        descriptor=self._runtime_source_descriptor(path,authorize(),external,grant_id)
        return self.artifacts.export(authorize,descriptor=descriptor)

    def import_attachment(self, file: FileReference, destination: str | None = None, *,
                          expected_sha256: str | None = None, expected_size_bytes: int | None = None) -> dict[str, Any]:
        if self.media_settings.attachment_mode == 'off':
            raise PermissionError('Attachment downloads are disabled in local media settings')
        validate_reference(file)
        expected_sha256 = self._validate_expected_sha256(expected_sha256)
        if expected_size_bytes is not None:
            _bounded_int(expected_size_bytes, minimum=0, maximum=32*1024*1024, label='expected_size_bytes')
        # The supplied name/MIME never chooses a filesystem path or launches a
        # parser. The caller can explicitly choose a relative destination.
        destination = destination if destination is not None else f'upload-{secrets.token_hex(12)}.bin'
        target = self.jail.resolve(destination, must_exist=False, allow_root=False, operation='write')
        self.jail.resolve(self.jail.relative(target.parent), must_exist=True, expect='directory', operation='write')
        if target.exists():
            raise FileExistsError('Attachment destination already exists; choose a new path')
        data = download_attachment(file['download_url'], self.media_settings.attachment_hosts,
                                   cancel=current_cancel_event(),
                                   proxy_url=self.media_settings.attachment_proxy_url
                                   if self.media_settings.attachment_mode == 'clash_proxy' else None)
        if expected_size_bytes is not None and len(data) != expected_size_bytes:
            raise ValueError('Attachment does not match expected byte count')
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError('Attachment does not match expected SHA-256')
        receipt = self._commit_attachment(destination, data)
        receipt['integrity'] = {'size_verified': expected_size_bytes is not None,
                                'sha256_verified': expected_sha256 is not None}
        return receipt

    @coordinate_mutation('destination')
    def _commit_attachment(self, destination: str, data: bytes) -> dict[str, Any]:
        target = self.jail.resolve(destination, must_exist=False, allow_root=False, operation='write')
        self.jail.resolve(self.jail.relative(target.parent), must_exist=True, expect='directory', operation='write')
        self._check_cancelled()
        if target.exists():
            raise FileExistsError('Attachment destination already exists; choose a new path')
        descriptor, name = tempfile.mkstemp(prefix='.tiancheng-upload-', dir=target.parent)
        temporary = Path(name)
        receipt = None
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self.jail.resolve(self.jail.relative(temporary), must_exist=True, expect='file', operation='write')
            self.jail.resolve(destination, must_exist=False, allow_root=False, operation='write')
            self._check_cancelled()
            # Same-filesystem hardlink is an atomic exclusive commit on NTFS
            # and POSIX. Unsupported filesystems fail; no replacing fallback.
            os.link(temporary, target)
            receipt = {'path': self.jail.relative(target), 'bytes_written': len(data),
                    'sha256': hashlib.sha256(data).hexdigest(), 'created': True,
                    'atomic_no_overwrite': True,
                    'media': {'source_bytes': len(data), 'source_sha256': hashlib.sha256(data).hexdigest()}}
            return receipt
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                if receipt is not None:
                    receipt['staging_cleanup_pending'] = True

    def read_text(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_bytes: int = DEFAULT_READ_BYTES,
    ) -> dict[str, Any]:
        maximum = _bounded_int(
            max_bytes, minimum=1, maximum=MAX_READ_BYTES, label="max_bytes"
        )
        if start_line is not None:
            start_line = _bounded_int(
                start_line, minimum=1, maximum=10_000_000, label="start_line"
            )
        if end_line is not None:
            end_line = _bounded_int(
                end_line, minimum=1, maximum=10_000_000, label="end_line"
            )
        if end_line is not None and start_line is None:
            start_line = 1
        if start_line is not None and end_line is not None and end_line < start_line:
            raise ValueError("end_line must be greater than or equal to start_line")

        checked = self.jail.resolve(path, must_exist=True, expect="file")
        file_size = checked.stat().st_size
        scan_limit = min(MAX_TEXT_SCAN_BYTES, max(maximum + 4, maximum))
        if start_line is not None or end_line is not None:
            scan_limit = MAX_TEXT_SCAN_BYTES
        with checked.open("rb") as stream:
            data = stream.read(scan_limit + 1)
        scan_truncated = len(data) > scan_limit
        if scan_truncated:
            data = data[:scan_limit]
        encoding = _detect_encoding(data)
        try:
            decoded = _decode_text(data, encoding, allow_incomplete_tail=scan_truncated)
        except UnicodeDecodeError as exc:
            raise ValueError("File is not valid UTF text and was refused") from exc

        selected = decoded
        actual_start = 1
        actual_end: int | None = None
        selection_truncated = False
        if start_line is not None or end_line is not None:
            lines = decoded.splitlines(keepends=True)
            actual_start = start_line or 1
            stop = end_line if end_line is not None else len(lines)
            selected = "".join(lines[actual_start - 1 : stop])
            actual_end = min(stop, len(lines)) if lines else 0
            selection_truncated = actual_start > 1 or stop < len(lines)

        content, output_truncated, returned_bytes = _truncate_utf8(selected, maximum)
        return {
            "path": self.jail.relative(checked),
            "content": content,
            "encoding": encoding,
            "file_size_bytes": file_size,
            "returned_bytes": returned_bytes,
            "start_line": actual_start,
            "end_line": actual_end,
            "truncated": scan_truncated or selection_truncated or output_truncated,
            "scan_truncated": scan_truncated,
            "output_truncated": output_truncated,
            "max_bytes": maximum,
        }

    def read_text_chunk(
        self,
        path: str,
        offset_bytes: int = 0,
        max_bytes: int = DEFAULT_READ_BYTES,
    ) -> dict[str, Any]:
        """Read a bounded source-byte chunk and return a stable continuation cursor."""

        offset = _bounded_int(
            offset_bytes, minimum=0, maximum=2**63 - 1, label="offset_bytes"
        )
        maximum = _bounded_int(
            max_bytes, minimum=4, maximum=MAX_READ_BYTES, label="max_bytes"
        )
        checked = self.jail.resolve(path, must_exist=True, expect="file")
        file_size = checked.stat().st_size
        if offset > file_size:
            raise ValueError("offset_bytes is beyond the end of the file")
        with checked.open("rb") as stream:
            sample = stream.read(8192)
            encoding = _detect_encoding(sample)
            if encoding == "utf-16" and offset % 2:
                raise ValueError("UTF-16 offset_bytes must be aligned to a 2-byte boundary")
            stream.seek(offset)
            data = stream.read(maximum)
        at_eof = offset + len(data) >= file_size
        if encoding != "utf-16" and b"\x00" in data:
            raise ValueError("Binary file refused: NUL byte detected")

        decode_encoding = encoding
        bom_bytes = 0
        if encoding == "utf-8-sig" and offset > 0:
            decode_encoding = "utf-8"
        elif encoding == "utf-16":
            if sample.startswith(codecs.BOM_UTF16_BE):
                decode_encoding = "utf-16" if offset == 0 else "utf-16-be"
            else:
                decode_encoding = "utf-16" if offset == 0 else "utf-16-le"
        try:
            content = _decode_text(
                data,
                decode_encoding,
                allow_incomplete_tail=not at_eof,
            )
        except UnicodeDecodeError as exc:
            raise ValueError(
                "Chunk is not valid UTF text; use the previous next_offset_bytes cursor"
            ) from exc

        if offset == 0 and encoding == "utf-8-sig":
            bom_bytes = len(codecs.BOM_UTF8)
            consumed = bom_bytes + len(content.encode("utf-8"))
        elif offset == 0 and encoding == "utf-16":
            bom_bytes = 2
            endian = "utf-16-be" if sample.startswith(codecs.BOM_UTF16_BE) else "utf-16-le"
            consumed = bom_bytes + len(content.encode(endian))
        else:
            consumed = len(content.encode(decode_encoding))
        next_offset = offset + consumed
        if data and next_offset == offset:
            raise ValueError("max_bytes is too small to decode the next text character")
        return {
            "path": self.jail.relative(checked),
            "content": content,
            "encoding": encoding,
            "file_size_bytes": file_size,
            "offset_bytes": offset,
            "returned_source_bytes": consumed,
            "next_offset_bytes": next_offset,
            "eof": next_offset >= file_size,
            "max_bytes": maximum,
        }

    @staticmethod
    def _sha256_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _validate_expected_sha256(value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
            raise ValueError("expected_sha256 must be a 64-character hexadecimal SHA-256")
        return value.casefold()

    def _atomic_replace_bytes(self, target: Path, data: bytes) -> None:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".tiancheng-write-", dir=target.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self.jail.resolve(self.jail.relative(target), must_exist=False, allow_root=False)
            self._check_cancelled()
            os.replace(temporary, target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    @coordinate_mutation("path")
    def write_text(
        self,
        path: str,
        content: str,
        create_parents: bool = True,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(content, str):
            raise TypeError("content must be text")
        target = self.jail.resolve(path, must_exist=False, allow_root=False)
        if target.exists() and not target.is_file():
            raise IsADirectoryError(f"Cannot overwrite a directory: {path}")
        existed = target.exists()
        expected_hash = self._validate_expected_sha256(expected_sha256)
        previous_hash: str | None = None
        if existed:
            previous_hash = self._sha256_bytes(target.read_bytes())
        if expected_hash is not None and previous_hash != expected_hash:
            raise RuntimeError("File changed since it was read; expected_sha256 does not match")
        parent = target.parent
        if not parent.exists():
            if not create_parents:
                raise FileNotFoundError("Parent directory does not exist")
            self.jail.resolve(self.jail.relative(parent), must_exist=False)
            parent.mkdir(parents=True, exist_ok=False)
        self.jail.resolve(self.jail.relative(parent), must_exist=True, expect="directory")
        encoded = content.encode("utf-8")
        self._atomic_replace_bytes(target, encoded)
        return {
            "path": self.jail.relative(target),
            "bytes_written": len(encoded),
            "created": not existed,
            "atomic_replace": True,
            "previous_sha256": previous_hash,
            "sha256": self._sha256_bytes(encoded),
        }

    @coordinate_mutation("path")
    def edit_text(
        self,
        path: str,
        old_text: str,
        new_text: str,
        expected_replacements: int = 1,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Atomically perform an exact, count-checked text replacement."""

        if not isinstance(old_text, str) or not old_text:
            raise ValueError("old_text must be non-empty text")
        if not isinstance(new_text, str):
            raise TypeError("new_text must be text")
        if old_text == new_text:
            raise ValueError("old_text and new_text must differ")
        expected_count = _bounded_int(
            expected_replacements,
            minimum=1,
            maximum=10_000,
            label="expected_replacements",
        )
        checked = self.jail.resolve(path, must_exist=True, expect="file", allow_root=False)
        size = checked.stat().st_size
        if size > MAX_EDIT_FILE_BYTES:
            raise ValueError(f"Exact text editing is limited to {MAX_EDIT_FILE_BYTES} bytes")
        data = checked.read_bytes()
        before_hash = self._sha256_bytes(data)
        expected_hash = self._validate_expected_sha256(expected_sha256)
        if expected_hash is not None and before_hash != expected_hash:
            raise RuntimeError("File changed since it was read; expected_sha256 does not match")
        encoding = _detect_encoding(data)
        try:
            text = _decode_text(data, encoding, allow_incomplete_tail=False)
        except UnicodeDecodeError as exc:
            raise ValueError("File is not valid UTF text and was refused") from exc
        actual_count = text.count(old_text)
        if actual_count != expected_count:
            raise RuntimeError(
                f"Exact replacement refused: expected {expected_count} matches, found {actual_count}"
            )
        updated = text.replace(old_text, new_text)
        if encoding == "utf-16" and data.startswith(codecs.BOM_UTF16_BE):
            encoded = codecs.BOM_UTF16_BE + updated.encode("utf-16-be")
        else:
            encoded = updated.encode(encoding)
        self._atomic_replace_bytes(checked, encoded)
        return {
            "path": self.jail.relative(checked),
            "replacements": actual_count,
            "bytes_written": len(encoded),
            "encoding": encoding,
            "previous_sha256": before_hash,
            "sha256": self._sha256_bytes(encoded),
            "atomic_replace": True,
        }

    @coordinate_mutation("path")
    def append_text(
        self,
        path: str,
        content: str,
        create_parents: bool = True,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(content, str):
            raise TypeError("content must be text")
        target = self.jail.resolve(path, must_exist=False, allow_root=False)
        if target.exists() and not target.is_file():
            raise IsADirectoryError(f"Cannot append to a directory: {path}")
        expected_hash = self._validate_expected_sha256(expected_sha256)
        previous_hash: str | None = None
        previous_data = b""
        if target.exists():
            previous_data = target.read_bytes()
            previous_hash = self._sha256_bytes(previous_data)
        if expected_hash is not None and previous_hash != expected_hash:
            raise RuntimeError("File changed since it was read; expected_sha256 does not match")
        if not target.parent.exists():
            if not create_parents:
                raise FileNotFoundError("Parent directory does not exist")
            target.parent.mkdir(parents=True, exist_ok=False)
        self.jail.resolve(self.jail.relative(target.parent), must_exist=True, expect="directory")
        encoded = content.encode("utf-8")
        updated = previous_data + encoded
        self._atomic_replace_bytes(target, updated)
        current_hash = self._sha256_bytes(updated)
        return {
            "path": self.jail.relative(target),
            "bytes_appended": len(encoded),
            "size": target.stat().st_size,
            "previous_sha256": previous_hash,
            "sha256": current_hash,
            "atomic_replace": True,
        }

    @coordinate_mutation("path")
    def mkdir(self, path: str, parents: bool = True, exist_ok: bool = True) -> dict[str, Any]:
        target = self.jail.resolve(path, must_exist=False, allow_root=False)
        existed = target.exists()
        if existed and not target.is_dir():
            raise FileExistsError(f"A file already exists at: {path}")
        target.mkdir(parents=parents, exist_ok=exist_ok)
        checked = self.jail.resolve(path, must_exist=True, expect="directory", allow_root=False)
        return {"path": self.jail.relative(checked), "created": not existed}

    @coordinate_mutation("source", "destination")
    def move(self, source: str, destination: str) -> dict[str, Any]:
        source_path = self.jail.resolve(source, must_exist=True, allow_root=False)
        destination_path = self.jail.resolve(destination, must_exist=False, allow_root=False)
        if destination_path.exists():
            raise FileExistsError("Destination already exists; move never overwrites")
        if source_path.is_dir() and source_path in destination_path.parents:
            raise ValueError("A directory cannot be moved inside itself")
        self.jail.reject_reparse_tree(source_path, operation="write", destination=destination_path)
        self._check_cancelled()
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        self.jail.resolve(
            self.jail.relative(destination_path.parent), must_exist=True, expect="directory"
        )
        moved = Path(shutil.move(str(source_path), str(destination_path)))
        return {
            "source": source,
            "destination": self.jail.relative(moved.resolve(strict=True)),
        }

    @coordinate_mutation("source", "destination")
    def copy(self, source: str, destination: str) -> dict[str, Any]:
        source_path = self.jail.resolve(source, must_exist=True, allow_root=False, operation="read")
        destination_path = self.jail.resolve(destination, must_exist=False, allow_root=False)
        if destination_path.exists():
            raise FileExistsError("Destination already exists; copy never overwrites")
        if source_path.is_dir() and source_path in destination_path.parents:
            raise ValueError("A directory cannot be copied inside itself")
        self.jail.reject_reparse_tree(source_path, operation="read", destination=destination_path)
        self._check_cancelled()
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        self.jail.resolve(
            self.jail.relative(destination_path.parent), must_exist=True, expect="directory"
        )
        if source_path.is_dir():
            shutil.copytree(source_path, destination_path, symlinks=True)
        else:
            shutil.copy2(source_path, destination_path, follow_symlinks=False)
        return {
            "source": self.jail.relative(source_path),
            "destination": self.jail.relative(destination_path),
            "type": "directory" if destination_path.is_dir() else "file",
        }

    @coordinate_mutation(whole_workspace=True)
    def delete(self, path: str) -> dict[str, Any]:
        target = self.jail.resolve(path, must_exist=True, allow_root=False)
        self.jail.reject_reparse_tree(target, operation="delete")
        trash = self.jail.resolve(".tiancheng-trash", must_exist=False, allow_root=False)
        trash.mkdir(parents=True, exist_ok=True)
        if target == trash or trash in target.parents:
            raise WorkspaceSecurityError("Trash items must be restored or purged through the trash tools")
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        destination = trash / f"{timestamp}-{uuid.uuid4().hex[:8]}-{target.name}"
        destination = self.jail.resolve(
            self.jail.relative(destination), must_exist=False, allow_root=False
        )
        metadata_directory = self._trash_metadata_directory(trash, create=True)
        metadata_path = metadata_directory / f"{destination.name}.json"
        metadata = {
            "original_path": self.jail.relative(target),
            "trash_path": self.jail.relative(destination),
            "deleted_at": datetime.now(UTC).isoformat(),
        }
        # This durable intent is sufficient to restore even if the server stops
        # immediately after the payload move. Metadata failure leaves the source.
        self._atomic_replace_bytes(metadata_path, json.dumps(
            metadata, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8"))
        try:
            self._check_cancelled()
            os.replace(target, destination)
        except BaseException:
            try:
                metadata_path.unlink(missing_ok=True)
            except OSError:
                pass  # Orphan intent has no payload and is not a trash item.
            raise
        return {
            "original_path": metadata["original_path"],
            "trash_path": self.jail.relative(destination),
            "permanently_deleted": False,
        }

    def _trash_root(self) -> Path:
        trash = self.jail.resolve(".tiancheng-trash", must_exist=False, allow_root=False)
        trash.mkdir(parents=True, exist_ok=True)
        return self.jail.resolve(
            ".tiancheng-trash", must_exist=True, expect="directory", allow_root=False
        )

    def _trash_metadata_directory(self, trash: Path, *, create: bool) -> Path:
        label = f"{self.jail.relative(trash)}/.metadata"
        metadata = self.jail.resolve(label, must_exist=False, allow_root=False)
        if not metadata.exists():
            if not create:
                return metadata
            metadata.mkdir()
        return self.jail.resolve(
            label, must_exist=True, expect="directory", allow_root=False
        )

    def _trash_item(self, trash_path: str) -> tuple[Path, Path]:
        trash = self._trash_root()
        item = self.jail.resolve(trash_path, must_exist=True, allow_root=False)
        if item.parent != trash or item.name == ".metadata":
            raise WorkspaceSecurityError("trash_path must name one direct trash item")
        return trash, item

    def _read_trash_metadata(self, trash: Path, item_name: str) -> dict[str, Any] | None:
        metadata_directory = self._trash_metadata_directory(trash, create=False)
        metadata_path = metadata_directory / f"{item_name}.json"
        if not metadata_path.is_file():
            return None
        metadata_path = self.jail.resolve(
            self.jail.relative(metadata_path), must_exist=True, expect="file", allow_root=False
        )
        try:
            value = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    @coordinate_mutation(whole_workspace=True)
    def trash_list(self, max_results: int = 200) -> dict[str, Any]:
        maximum = _bounded_int(
            max_results, minimum=1, maximum=MAX_GLOB_RESULTS, label="max_results"
        )
        trash = self._trash_root()
        items: list[dict[str, Any]] = []
        candidates = sorted(
            (entry for entry in trash.iterdir() if entry.name != ".metadata"),
            key=lambda entry: entry.name,
            reverse=True,
        )
        truncated = len(candidates) > maximum
        for entry in candidates[:maximum]:
            try:
                checked = self.jail.resolve(
                    self.jail.relative(entry), must_exist=True, allow_root=False
                )
                metadata = self._read_trash_metadata(trash, checked.name) or {}
                items.append(
                    {
                        **self._metadata(checked),
                        "original_path": metadata.get("original_path"),
                        "deleted_at": metadata.get("deleted_at"),
                    }
                )
            except WorkspaceSecurityError:
                items.append(
                    {
                        "path": self.jail.relative(entry),
                        "name": entry.name,
                        "type": "reparse_point",
                        "original_path": None,
                        "deleted_at": None,
                    }
                )
        return {
            "items": items,
            "count": len(items),
            "truncated": truncated,
            "max_results": maximum,
        }

    @coordinate_mutation(whole_workspace=True)
    def trash_restore(
        self, trash_path: str, destination: str | None = None
    ) -> dict[str, Any]:
        trash, item = self._trash_item(trash_path)
        metadata = self._read_trash_metadata(trash, item.name) or {}
        restore_label = destination or metadata.get("original_path")
        if not isinstance(restore_label, str) or not restore_label:
            raise ValueError("destination is required when trash metadata is unavailable")
        target = self.jail.resolve(restore_label, must_exist=False, allow_root=False)
        if target.exists():
            raise FileExistsError("Restore destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        self.jail.resolve(
            self.jail.relative(target.parent), must_exist=True, expect="directory"
        )
        self.jail.reject_reparse_tree(item)
        self._check_cancelled()
        os.replace(item, target)
        metadata_path = trash / ".metadata" / f"{item.name}.json"
        cleanup_pending = False
        try:
            metadata_path.unlink(missing_ok=True)
        except OSError:
            cleanup_pending = True
        return {
            "trash_path": trash_path,
            "restored_path": self.jail.relative(target),
            "restored": True,
            "metadata_cleanup_pending": cleanup_pending,
        }

    @coordinate_mutation(whole_workspace=True)
    def trash_purge(self, trash_path: str | None = None) -> dict[str, Any]:
        trash = self._trash_root()
        if trash_path is None:
            items = [entry for entry in trash.iterdir() if entry.name != ".metadata"]
        else:
            _trash, item = self._trash_item(trash_path)
            items = [item]
        purged: list[str] = []
        for item in items:
            checked = self.jail.resolve(
                self.jail.relative(item), must_exist=True, allow_root=False
            )
            self.jail.reject_reparse_tree(checked)
            label = self.jail.relative(checked)
            if checked.is_dir():
                shutil.rmtree(checked)
            else:
                checked.unlink()
            (trash / ".metadata" / f"{item.name}.json").unlink(missing_ok=True)
            purged.append(label)
        metadata_directory = trash / ".metadata"
        if metadata_directory.is_dir() and not any(metadata_directory.iterdir()):
            metadata_directory.rmdir()
        return {"purged": purged, "count": len(purged), "permanently_deleted": True}

    def glob(self, pattern: str, max_results: int = 200, base_path: str = ".") -> dict[str, Any]:
        maximum = _bounded_int(
            max_results, minimum=1, maximum=MAX_GLOB_RESULTS, label="max_results"
        )
        matcher = compile_glob(pattern)
        base = self.jail.resolve(base_path, must_exist=True, expect="directory")
        results: list[dict[str, Any]] = []
        truncated = False
        scanned_entries = 0
        for current, directories, files in os.walk(base, followlinks=False):
            self._check_cancelled()
            current_path = Path(current)
            safe_directories: list[str] = []
            for name in directories:
                self._check_cancelled()
                child = current_path / name
                try:
                    self.jail.resolve(self.jail.relative(child), must_exist=True)
                    safe_directories.append(name)
                except (WorkspaceSecurityError, PermissionError):
                    continue
            directories[:] = safe_directories
            for name in [*safe_directories, *files]:
                self._check_cancelled()
                scanned_entries += 1
                if scanned_entries > MAX_GLOB_SCANNED_ENTRIES:
                    truncated = True
                    break
                child = current_path / name
                try:
                    checked = self.jail.resolve(self.jail.relative(child), must_exist=True)
                except (WorkspaceSecurityError, PermissionError):
                    continue
                relative = self.jail.relative(checked)
                match_relative = checked.relative_to(base).as_posix()
                if matcher.fullmatch(match_relative):
                    if len(results) >= maximum:
                        truncated = True
                        break
                    results.append(
                        {
                            "path": relative,
                            "type": "directory" if checked.is_dir() else "file",
                        }
                    )
            if truncated:
                break
        return {
            "pattern": pattern,
            "base_path": self.jail.relative(base),
            "results": results,
            "truncated": truncated,
            "max_results": maximum,
            "scanned_entries": scanned_entries,
            "max_scanned_entries": MAX_GLOB_SCANNED_ENTRIES,
        }

    def search_text(
        self,
        query: str,
        glob_pattern: str = "**/*",
        case_sensitive: bool = False,
        max_results: int = 100,
        max_scan_bytes: int = 32 * 1024 * 1024,
        include_hidden: bool = True,
        respect_gitignore: bool = True,
        include_internal: bool = False,
        timeout_seconds: int = 30,
        base_path: str = ".",
    ) -> dict[str, Any]:
        self._check_cancelled()
        if not isinstance(query, str) or not query or "\x00" in query:
            raise ValueError("query must be non-empty text without NUL bytes")
        if "\r" in query or "\n" in query:
            raise ValueError("query must be a single-line literal")
        maximum = _bounded_int(
            max_results, minimum=1, maximum=MAX_SEARCH_RESULTS, label="max_results"
        )
        scan_limit = _bounded_int(
            max_scan_bytes,
            minimum=1,
            maximum=MAX_SEARCH_SCAN_BYTES,
            label="max_scan_bytes",
        )
        timeout = _bounded_int(
            timeout_seconds, minimum=1, maximum=120, label="timeout_seconds"
        )
        compile_glob(glob_pattern)
        base = self.jail.resolve(base_path, must_exist=True, expect="directory")
        if self.rg_executable:
            return self._search_text_rg(
                query,
                glob_pattern,
                case_sensitive,
                maximum,
                scan_limit,
                include_hidden,
                respect_gitignore,
                include_internal,
                timeout,
                base,
                self._cancel_event(),
            )
        result = self._search_text_python(
            query, glob_pattern, case_sensitive, maximum, scan_limit, base,
            self._cancel_event(), include_hidden=include_hidden, respect_gitignore=respect_gitignore,
            include_internal=include_internal, timeout_seconds=timeout,
        )
        result.update(
            {
                "engine": "python-fallback",
                "include_hidden": include_hidden,
                "respect_gitignore": respect_gitignore,
                "include_internal": include_internal,
                "base_path": self.jail.relative(base),
            }
        )
        return result

    def _search_text_rg(
        self,
        query: str,
        glob_pattern: str,
        case_sensitive: bool,
        maximum: int,
        scan_limit: int,
        include_hidden: bool,
        respect_gitignore: bool,
        include_internal: bool,
        timeout_seconds: int,
        base: Path,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        assert self.rg_executable is not None
        per_file_limit = min(MAX_SEARCH_FILE_BYTES, scan_limit)
        matcher = compile_glob(glob_pattern)
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        environment = {
            "SystemRoot": system_root,
            "WINDIR": os.environ.get("WINDIR", system_root),
            "PATH": os.pathsep.join(
                (str(Path(self.rg_executable).parent), str(Path(system_root) / "System32"))
            ),
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "NO_COLOR": "1",
        }

        selection = SearchCandidates(self.jail, base, glob_pattern, include_hidden,
            respect_gitignore, include_internal, scan_limit, per_file_limit,
            MAX_SEARCH_SCANNED_FILES, timeout_seconds, cancel_event).collect()
        self._capture_runtime_sources(selection.paths)
        started = selection.started
        candidates = [self.jail.relative(path) for path in selection.paths]
        scanned_files = len(candidates)
        scanned_bytes = selection.scanned_bytes
        scan_truncated = selection.truncated
        matches: list[dict[str, Any]] = []
        invalid_records = 0
        output_truncated = False
        batch_size = 128
        for offset in range(0, len(candidates), batch_size):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled("Job cancelled during ripgrep search")
            remaining = timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("ripgrep search timed out")
            arguments = [
                self.rg_executable,
                "--json",
                "--fixed-strings",
                "--max-filesize", str(per_file_limit),
                "--line-number",
                "--sort",
                "path",
                "--color",
                "never",
            ]
            if not case_sensitive:
                arguments.append("--ignore-case")
            arguments.extend(("--", query, *candidates[offset : offset + batch_size]))
            result = run_process_bounded(
                arguments,
                cwd=self.jail.root,
                env=environment,
                timeout_seconds=remaining,
                maximum_output=MAX_COMMAND_OUTPUT_BYTES,
                cancel_event=cancel_event,
            )
            if result["cancelled"]:
                raise JobCancelled("Job cancelled during ripgrep search")
            if result["timeout"]:
                raise TimeoutError("ripgrep search timed out")
            if result["exit_code"] not in {0, 1}:
                raise RuntimeError(f"ripgrep search failed: {result['stderr'].strip()}")
            output_truncated = output_truncated or result["stdout_truncated"] or result["stderr_truncated"]
            for raw_line in result["stdout"].splitlines():
                selection.check()
                try:
                    record = json.loads(raw_line)
                except json.JSONDecodeError:
                    invalid_records += 1
                    continue
                if record.get("type") != "match":
                    continue
                data = record.get("data", {})
                raw_path = data.get("path", {}).get("text")
                raw_context = data.get("lines", {}).get("text")
                line_number = data.get("line_number")
                if not isinstance(raw_path, str) or not isinstance(raw_context, str):
                    continue
                relative_label = raw_path.replace("\\", "/")
                if relative_label.startswith("./"):
                    relative_label = relative_label[2:]
                try:
                    checked = self.jail.resolve(relative_label, must_exist=True, expect="file")
                except (OSError, WorkspaceSecurityError):
                    continue
                checked_label = self.jail.relative(checked)
                match_relative = checked.relative_to(base).as_posix()
                if not matcher.fullmatch(match_relative):
                    continue
                context = raw_context.rstrip("\r\n").strip()
                if len(context) > 300:
                    context = context[:297] + "..."
                matches.append(
                    {
                        "path": checked_label,
                        "line": int(line_number),
                        "context": context,
                    }
                )
                if len(matches) >= maximum:
                    break
            if len(matches) >= maximum:
                break
        selection.check()
        truncated = (
            len(matches) >= maximum
            or scan_truncated
            or output_truncated
            or invalid_records > 0
        )
        return {
            "query": query,
            "glob_pattern": glob_pattern,
            "base_path": self.jail.relative(base),
            "case_sensitive": case_sensitive,
            "results": matches,
            "truncated": truncated,
            "engine": "ripgrep",
            "include_hidden": include_hidden,
            "respect_gitignore": respect_gitignore,
            "include_internal": include_internal,
            "max_results": maximum,
            "scanned_files": scanned_files,
            "scanned_bytes": scanned_bytes,
            "max_scan_bytes": scan_limit,
            "max_file_bytes": per_file_limit,
            "timeout_seconds": timeout_seconds,
            "output_truncated": output_truncated,
        }

    def _search_text_python(
        self,
        query: str,
        glob_pattern: str,
        case_sensitive: bool,
        maximum: int,
        scan_limit: int,
        base: Path,
        cancel_event: threading.Event | None = None,
        *, include_hidden: bool = True, respect_gitignore: bool = True,
        include_internal: bool = False, timeout_seconds: int = 30,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not query:
            raise ValueError("query must be non-empty text")
        needle = query if case_sensitive else query.casefold()
        results: list[dict[str, Any]] = []
        scanned_bytes = 0
        scanned_files = 0
        examined_files = 0
        skipped_binary = 0
        truncated = False
        selection = SearchCandidates(self.jail, base, glob_pattern, include_hidden,
            respect_gitignore, include_internal, scan_limit, min(MAX_SEARCH_FILE_BYTES, scan_limit),
            MAX_SEARCH_SCANNED_FILES, timeout_seconds, cancel_event).collect()
        self._capture_runtime_sources(selection.paths)
        truncated = selection.truncated
        examined_files = selection.examined_entries
        for checked in selection.paths:
            selection.check()
            checked = self.jail.resolve(self.jail.relative(checked), must_exist=True, expect="file")
            relative = self.jail.relative(checked)
            selection.check()
            with checked.open('rb') as stream:
                data = stream.read(min(MAX_SEARCH_FILE_BYTES, scan_limit - scanned_bytes) + 1)
            selection.check()
            if len(data) > min(MAX_SEARCH_FILE_BYTES, scan_limit - scanned_bytes):
                truncated = True
                break
            scanned_bytes += len(data)
            scanned_files += 1
            try:
                encoding = _detect_encoding(data[:8192])
                text = _decode_text(data, encoding, allow_incomplete_tail=False)
            except (UnicodeDecodeError, ValueError):
                skipped_binary += 1
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                selection.check()
                haystack = line if case_sensitive else line.casefold()
                if needle in haystack:
                    context = line.strip()
                    if len(context) > 300:
                        context = context[:297] + "..."
                    results.append(
                        {"path": relative, "line": line_number, "context": context}
                    )
                    if len(results) >= maximum:
                        truncated = True
                        break
            if len(results) >= maximum:
                break
        selection.check()
        return {
            "query": query,
            "glob_pattern": glob_pattern,
            "base_path": self.jail.relative(base),
            "case_sensitive": case_sensitive,
            "results": results,
            "truncated": truncated,
            "scanned_files": scanned_files,
            "examined_files": examined_files,
            "scanned_bytes": scanned_bytes,
            "skipped_binary_files": skipped_binary,
            "max_results": maximum,
            "max_scan_bytes": scan_limit,
            "max_file_bytes": min(MAX_SEARCH_FILE_BYTES, scan_limit),
            "max_scanned_files": MAX_SEARCH_SCANNED_FILES,
            "timeout_seconds": timeout_seconds,
        }

    def _git_environment(self) -> dict[str, str]:
        if not self.git_executable:
            raise RuntimeError("Git is not available")
        git_command_directory = Path(self.git_executable).resolve().parent
        git_root = git_command_directory.parent
        executable_directories = [
            git_command_directory,
            git_root / "mingw64/bin",
            git_root / "usr/bin",
        ]
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        environment = {
            "SystemRoot": system_root,
            "WINDIR": os.environ.get("WINDIR", system_root),
            "ComSpec": os.environ.get("ComSpec", str(Path(system_root) / "System32/cmd.exe")),
            "PATH": os.pathsep.join(
                str(path) for path in [*executable_directories, Path(system_root) / "System32"]
                if path.is_dir()
            ),
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "Never",
            "GIT_PAGER": "cat",
            "PAGER": "cat",
            "LC_ALL": "C.UTF-8",
        }
        environment.update(base_environment())
        return environment

    def _find_repo(self, repo: str) -> tuple[Path, Path]:
        start = self.jail.resolve(repo, must_exist=True, expect="directory")
        current = start
        while True:
            marker = current / ".git"
            if os.path.lexists(marker):
                if not marker.is_dir():
                    raise WorkspaceSecurityError(
                        "Only standalone repositories with a real .git directory are supported"
                    )
                checked_marker = self.jail.resolve(
                    self.jail.relative(marker), must_exist=True, expect="directory"
                )
                self._validate_git_directory(checked_marker)
                return current, checked_marker
            if current == self.jail.root:
                break
            current = current.parent
        raise ValueError("No local Git repository found at or above the requested path")

    def _validate_git_directory(self, git_directory: Path) -> None:
        self.jail.reject_reparse_tree(git_directory)
        alternates = git_directory / "objects/info/alternates"
        if alternates.exists():
            raise WorkspaceSecurityError("Git object alternates are not allowed")
        if not self.git_executable:
            raise RuntimeError("Git is not available")
        GitRuntime(self.git_executable, run_process_bounded).validate_config(
            git_directory / "config", env=self._git_environment(),
            timeout_seconds=10, maximum_output=2 * 1024 * 1024,
            cancel_event=self._cancel_event(),
        )

    def _git(
        self,
        repo_path: Path,
        arguments: Sequence[str],
        *,
        max_output: int = DEFAULT_GIT_OUTPUT_BYTES,
        timeout_seconds: int = 30,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not self.git_executable:
            raise RuntimeError("Git is not available")
        environment = self._git_environment()
        if extra_env:
            environment.update(extra_env)
        # init/clone also pass here: validate an existing containing repo,
        # then apply the same safeguards even when no repository exists yet.
        current = repo_path
        while True:
            marker = current / ".git"
            if os.path.lexists(marker):
                checked = self.jail.resolve(self.jail.relative(marker), must_exist=True, expect="directory")
                self._validate_git_directory(checked)
                break
            if current == self.jail.root:
                break
            current = current.parent
        result = GitRuntime(self.git_executable, run_process_bounded).run(
            repo_path, arguments, allow_exec=self.allow_exec,
            env=environment,
            timeout_seconds=timeout_seconds,
            maximum_output=max_output,
            cancel_event=self._cancel_event(),
        )
        if result["cancelled"]:
            raise JobCancelled("Git command cancelled")
        if result["timeout"]:
            raise TimeoutError("Git command timed out")
        return result

    @staticmethod
    def _git_error(result: dict[str, Any]) -> str:
        return _redact_git_text((result.get("stderr", "") or "").strip()) or "unknown Git error"

    def git_init(self, path: str = ".") -> dict[str, Any]:
        target = self.jail.resolve(path, must_exist=False)
        target.mkdir(parents=True, exist_ok=True)
        self.jail.resolve(path, must_exist=True, expect="directory")
        if os.path.lexists(target / ".git"):
            raise FileExistsError("A Git repository already exists at this path")
        result = self._git(target, ["init", "-b", "main", "."])
        if result["exit_code"] != 0:
            raise RuntimeError(f"git init failed: {self._git_error(result)}")
        return {"repository": self.jail.relative(target), "initialized": True}

    def git_status(self, repo: str = ".") -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        result = self._git(repo_path, ["status", "--short", "--branch", "--untracked-files=all"])
        if result["exit_code"] != 0:
            raise RuntimeError(f"git status failed: {self._git_error(result)}")
        return {
            "repository": self.jail.relative(repo_path),
            "status": result["stdout"],
            "truncated": result["stdout_truncated"],
        }

    def _repo_relative_path(self, repo_path: Path, value: str) -> str:
        repo_label = self.jail.relative(repo_path)
        combined = value if repo_label == "." else f"{repo_label}/{value}"
        checked = self.jail.resolve(combined, must_exist=False)
        try:
            relative = checked.relative_to(repo_path)
        except ValueError as exc:
            raise WorkspaceSecurityError("Git file path must be inside the repository") from exc
        return relative.as_posix() or "."

    def git_diff(
        self,
        repo: str = ".",
        staged: bool = False,
        path: str | None = None,
        max_bytes: int = DEFAULT_GIT_OUTPUT_BYTES,
    ) -> dict[str, Any]:
        maximum = _bounded_int(
            max_bytes, minimum=1, maximum=MAX_COMMAND_OUTPUT_BYTES, label="max_bytes"
        )
        repo_path, _ = self._find_repo(repo)
        arguments = ["diff", "--no-ext-diff", "--no-textconv"]
        if staged:
            arguments.append("--cached")
        if path is not None:
            arguments.extend(("--", self._repo_relative_path(repo_path, path)))
        result = self._git(repo_path, arguments, max_output=maximum)
        if result["exit_code"] != 0:
            raise RuntimeError(f"git diff failed: {self._git_error(result)}")
        return {
            "repository": self.jail.relative(repo_path),
            "staged": staged,
            "diff": result["stdout"],
            "truncated": result["stdout_truncated"],
            "max_bytes": maximum,
        }

    def git_log(self, repo: str = ".", limit: int = 20) -> dict[str, Any]:
        count = _bounded_int(limit, minimum=1, maximum=100, label="limit")
        repo_path, _ = self._find_repo(repo)
        result = self._git(
            repo_path,
            ["log", f"-{count}", "--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s"],
        )
        if result["exit_code"] not in {0, 128}:
            raise RuntimeError(f"git log failed: {self._git_error(result)}")
        commits = []
        for line in result["stdout"].splitlines():
            fields = line.split("\x1f", 4)
            if len(fields) == 5:
                commits.append(
                    {
                        "hash": fields[0],
                        "short_hash": fields[1],
                        "author": fields[2],
                        "authored_at": fields[3],
                        "subject": fields[4],
                    }
                )
        return {"repository": self.jail.relative(repo_path), "commits": commits}

    def git_add(self, paths: list[str], repo: str = ".") -> dict[str, Any]:
        if not paths or len(paths) > 200:
            raise ValueError("paths must contain between 1 and 200 entries")
        repo_path, _ = self._find_repo(repo)
        relative_paths = [self._repo_relative_path(repo_path, value) for value in paths]
        result = self._git(repo_path, ["add", "--", *relative_paths])
        if result["exit_code"] != 0:
            raise RuntimeError(f"git add failed: {self._git_error(result)}")
        return {"repository": self.jail.relative(repo_path), "added": relative_paths}

    def git_commit(
        self,
        message: str,
        repo: str = ".",
        author_name: str | None = None,
        author_email: str | None = None,
    ) -> dict[str, Any]:
        for label, value, maximum in (("message", message, 10_000),):
            if not isinstance(value, str) or not value or "\x00" in value or len(value) > maximum:
                raise ValueError(f"{label} is invalid")
        if (author_name is None) != (author_email is None):
            raise ValueError("author_name and author_email must be provided together")
        if author_name is not None and author_email is not None:
            for label, value, maximum in (
                ("author_name", author_name, 200),
                ("author_email", author_email, 320),
            ):
                if not value or "\x00" in value or len(value) > maximum:
                    raise ValueError(f"{label} is invalid")
                if "\n" in value or "\r" in value:
                    raise ValueError("Git author identity cannot contain line breaks")
        repo_path, _ = self._find_repo(repo)
        identity_source = "explicit"
        identity: dict[str, str] = {}
        if author_name is None:
            configured_name = self._git(repo_path, ["config", "--get", "user.name"], max_output=4096)
            configured_email = self._git(repo_path, ["config", "--get", "user.email"], max_output=4096)
            if configured_name["exit_code"] == 0 and configured_email["exit_code"] == 0:
                identity_source = "git-config"
            else:
                author_name = "TianCheng MCP"
                author_email = "tiancheng@local.invalid"
                identity_source = "fallback"
        if author_name is not None and author_email is not None:
            identity = {
                "GIT_AUTHOR_NAME": author_name,
                "GIT_AUTHOR_EMAIL": author_email,
                "GIT_COMMITTER_NAME": author_name,
                "GIT_COMMITTER_EMAIL": author_email,
            }
        result = self._git(
            repo_path,
            ["-c", "core.hooksPath=NUL", "-c", "commit.gpgSign=false", "commit", "-m", message],
            extra_env=identity,
        )
        if result["exit_code"] != 0:
            raise RuntimeError(f"git commit failed: {self._git_error(result)}")
        verify = self._git(repo_path, ["rev-parse", "HEAD"], max_output=4096)
        if verify["exit_code"] != 0:
            raise RuntimeError("Commit succeeded but HEAD could not be verified")
        return {
            "repository": self.jail.relative(repo_path),
            "commit": verify["stdout"].strip(),
            "summary": result["stdout"].strip(),
            "identity_source": identity_source,
        }

    @staticmethod
    def _validate_remote_name(name: str) -> str:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
            raise ValueError("Remote name must use letters, digits, dot, underscore, or dash")
        return name

    def _prepare_remote_url(self, value: str, *, base: Path) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 4096
            or "\x00" in value
            or "\r" in value
            or "\n" in value
        ):
            raise ValueError("Remote URL must be bounded single-line text")
        raw = value.strip()
        windows = PureWindowsPath(raw.replace("/", "\\"))
        if windows.drive or windows.root:
            raise WorkspaceSecurityError(
                "Local Git remotes must use a workspace-relative path"
            )
        parsed = urlsplit(raw)
        if parsed.scheme:
            scheme = parsed.scheme.casefold()
            if scheme not in {"https", "ssh", "git"}:
                raise ValueError("Remote URL scheme must be https, ssh, or git")
            if not parsed.hostname:
                raise ValueError("Remote URL must include a host")
            if parsed.password or (scheme == "https" and parsed.username):
                raise ValueError("Remote URLs cannot embed credentials")
            return raw
        scp = re.fullmatch(
            r"(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+):(?P<path>[^\s]+)",
            raw,
        )
        if scp:
            return raw
        base_label = self.jail.relative(base)
        combined = raw if base_label == "." else f"{base_label}/{raw}"
        local = self.jail.resolve(combined, must_exist=True)
        return str(local)

    @staticmethod
    def _display_remote_url(value: str) -> str:
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.hostname:
            return value
        host = parsed.hostname
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))

    @staticmethod
    def _git_command_result(repo: str, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "repository": repo,
            "exit_code": result["exit_code"],
            "output": _redact_git_text(
                result["stdout"].strip() or result["stderr"].strip()
            ),
            "stdout_truncated": result["stdout_truncated"],
            "stderr_truncated": result["stderr_truncated"],
        }

    def git_remote_list(self, repo: str = ".") -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        names_result = self._git(repo_path, ["remote"])
        if names_result["exit_code"] != 0:
            raise RuntimeError(f"git remote failed: {self._git_error(names_result)}")
        remotes = []
        for name in names_result["stdout"].splitlines():
            name = name.strip()
            if not name:
                continue
            fetch = self._git(repo_path, ["remote", "get-url", "--all", name])
            push = self._git(repo_path, ["remote", "get-url", "--push", "--all", name])
            remotes.append(
                {
                    "name": name,
                    "fetch_urls": [
                        self._display_remote_url(url)
                        for url in fetch["stdout"].splitlines()
                        if url.strip()
                    ],
                    "push_urls": [
                        self._display_remote_url(url)
                        for url in push["stdout"].splitlines()
                        if url.strip()
                    ],
                }
            )
        return {"repository": self.jail.relative(repo_path), "remotes": remotes}

    def git_remote_add(self, name: str, url: str, repo: str = ".") -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        remote = self._validate_remote_name(name)
        checked_url = self._prepare_remote_url(url, base=repo_path)
        result = self._git(repo_path, ["remote", "add", remote, checked_url])
        if result["exit_code"] != 0:
            raise RuntimeError(f"git remote add failed: {self._git_error(result)}")
        return {
            "repository": self.jail.relative(repo_path),
            "remote": remote,
            "url": self._display_remote_url(checked_url),
        }

    def git_remote_set_url(self, name: str, url: str, repo: str = ".") -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        remote = self._validate_remote_name(name)
        checked_url = self._prepare_remote_url(url, base=repo_path)
        result = self._git(repo_path, ["remote", "set-url", remote, checked_url])
        if result["exit_code"] != 0:
            raise RuntimeError(f"git remote set-url failed: {self._git_error(result)}")
        return {
            "repository": self.jail.relative(repo_path),
            "remote": remote,
            "url": self._display_remote_url(checked_url),
        }

    def git_remote_remove(self, name: str, repo: str = ".") -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        remote = self._validate_remote_name(name)
        result = self._git(repo_path, ["remote", "remove", remote])
        if result["exit_code"] != 0:
            raise RuntimeError(f"git remote remove failed: {self._git_error(result)}")
        return {"repository": self.jail.relative(repo_path), "removed": remote}

    def git_clone(self, url: str, destination: str) -> dict[str, Any]:
        target = self.jail.resolve(destination, must_exist=False, allow_root=False)
        if target.exists():
            raise FileExistsError("Clone destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        parent = self.jail.resolve(
            self.jail.relative(target.parent), must_exist=True, expect="directory"
        )
        checked_url = self._prepare_remote_url(url, base=self.jail.root)
        result = self._git(
            parent,
            ["clone", "--no-recurse-submodules", "--", checked_url, target.name],
            timeout_seconds=300,
            max_output=MAX_COMMAND_OUTPUT_BYTES,
        )
        if result["exit_code"] != 0:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError(f"git clone failed: {self._git_error(result)}")
        self._find_repo(self.jail.relative(target))
        return {
            "repository": self.jail.relative(target),
            "url": self._display_remote_url(checked_url),
            "output": (result["stdout"].strip() or result["stderr"].strip()),
        }

    def git_fetch(
        self,
        repo: str = ".",
        remote: str = "origin",
        prune: bool = True,
        tags: bool = False,
    ) -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        remote_name = self._validate_remote_name(remote)
        arguments = ["fetch"]
        if prune:
            arguments.append("--prune")
        if tags:
            arguments.append("--tags")
        arguments.extend(("--", remote_name))
        result = self._git(
            repo_path,
            arguments,
            timeout_seconds=300,
            max_output=MAX_COMMAND_OUTPUT_BYTES,
        )
        if result["exit_code"] != 0:
            raise RuntimeError(f"git fetch failed: {self._git_error(result)}")
        return self._git_command_result(self.jail.relative(repo_path), result)

    def git_pull(
        self,
        repo: str = ".",
        remote: str = "origin",
        branch: str | None = None,
        strategy: str = "ff-only",
    ) -> dict[str, Any]:
        if strategy not in {"ff-only", "rebase", "merge"}:
            raise ValueError("strategy must be ff-only, rebase, or merge")
        repo_path, _ = self._find_repo(repo)
        remote_name = self._validate_remote_name(remote)
        arguments = [
            "-c",
            "core.hooksPath=NUL" if os.name == "nt" else "core.hooksPath=/dev/null",
            "pull",
            {"ff-only": "--ff-only", "rebase": "--rebase", "merge": "--no-rebase"}[strategy],
            "--",
            remote_name,
        ]
        if branch:
            arguments.append(branch)
        result = self._git(
            repo_path,
            arguments,
            timeout_seconds=300,
            max_output=MAX_COMMAND_OUTPUT_BYTES,
        )
        if result["exit_code"] != 0:
            raise RuntimeError(f"git pull failed: {self._git_error(result)}")
        response = self._git_command_result(self.jail.relative(repo_path), result)
        response.update({"remote": remote_name, "branch": branch, "strategy": strategy})
        return response

    def git_push(
        self,
        repo: str = ".",
        remote: str = "origin",
        branch: str | None = None,
        set_upstream: bool = False,
        force_with_lease: bool = False,
        tags: bool = False,
    ) -> dict[str, Any]:
        repo_path, _ = self._find_repo(repo)
        remote_name = self._validate_remote_name(remote)
        arguments = ["push"]
        if set_upstream:
            arguments.append("--set-upstream")
        if force_with_lease:
            arguments.append("--force-with-lease")
        if tags:
            arguments.append("--tags")
        arguments.extend(("--", remote_name))
        if branch:
            arguments.append(branch)
        result = self._git(
            repo_path,
            arguments,
            timeout_seconds=300,
            max_output=MAX_COMMAND_OUTPUT_BYTES,
        )
        if result["exit_code"] != 0:
            raise RuntimeError(f"git push failed: {self._git_error(result)}")
        response = self._git_command_result(self.jail.relative(repo_path), result)
        response.update(
            {
                "remote": remote_name,
                "branch": branch,
                "set_upstream": set_upstream,
                "force_with_lease": force_with_lease,
                "tags": tags,
            }
        )
        return response

    def _discover_exec_commands(self) -> dict[str, list[str]]:
        return discover_exec_commands(self.jail.root)

    def _discover_agent_only_commands(self) -> dict[str, list[str]]:
        context = DiscoveryContext(self.jail.root, node=self._exec_commands.get("node"), configured_entry=self._pi_cli_entry)
        discovered = discover_provider_commands(context, exec_builtin=False)
        for command in discovered.values():
            executable = Path(command[0]).resolve()
            try:
                executable.relative_to(self.jail.root)
            except ValueError:
                continue
            raise WorkspaceSecurityError(
                "Refusing an agent executable from inside the workspace"
            )
        return discovered

    @staticmethod
    def _windows_user_profile_credential(name: str) -> str | None:
        """Resolve only a profile-declared user variable, without logging it."""
        return windows_user_value(name)

    def _execution_environment(
        self,
        *,
        include_passthrough_env: bool = True,
        profile_credential_env: str | None = None,
        agent_profile: str | None = None,
        overrides: Mapping[str, str] | None = None,
        runtime_home: tuple[str, str] | None = None,
        include_agent_proxy: bool = False,
    ) -> dict[str, str]:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        executable_directories = {
            str(Path(command[0]).resolve().parent)
            for command in {**self._exec_commands, **self._ordinary_exec_commands}.values()
        }
        temporary = self.jail.root / ".tiancheng-tmp"
        temporary.mkdir(parents=True, exist_ok=True)
        environment = {
            "SystemRoot": system_root,
            "WINDIR": os.environ.get("WINDIR", system_root),
            "ComSpec": os.environ.get("ComSpec", str(Path(system_root) / "System32/cmd.exe")),
            "PATH": os.pathsep.join(sorted(executable_directories) + [str(Path(system_root) / "System32")]),
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "NPM_CONFIG_CACHE": str(temporary / "npm-cache"),
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "PIP_CACHE_DIR": str(temporary / "pip-cache"),
            "PYTHONPYCACHEPREFIX": str(temporary / "pycache"),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "UV_CACHE_DIR": str(temporary / "uv-cache"),
            "NO_COLOR": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "Never",
        }
        profile_keys = self._environment_credential_names
        policy = self.execution_environment if include_passthrough_env else EnvironmentPolicy()
        environment = policy.build(environment, credential_names=profile_keys)
        if profile_credential_env is not None and not self.environment_runtime.has_rule(profile_credential_env):
            # Source order is host-configurable and shared by every provider.
            value, _ = self.environment_runtime.resolve(
                profile_credential_env, self.environment_runtime.policy.credential_sources,
                dotenv=self._agent_credentials)
            if value is not None:
                environment[profile_credential_env] = value
                if value:
                    # User-environment fallback can change after startup. Keep
                    # its values out of durable result projections as well.
                    with self._agent_lock:
                        self._persistence_secrets = tuple(sorted(
                            {*self._persistence_secrets, value}, key=len, reverse=True))
        for name, value in (overrides or {}).items():
            if name not in _AGENT_ENVIRONMENT_OVERRIDE_NAMES:
                raise PermissionError(
                    f"Per-run environment variable {name!r} is not adapter-owned"
                )
            if not isinstance(value, str) or "\x00" in value or len(value) > 4096:
                raise ValueError(
                    f"Per-run environment variable {name!r} must be bounded text"
                )
            environment[name] = value
        if runtime_home is not None:
            # (provider home variable, path) from a server-owned AgentProfile.
            # It is a dedicated parameter rather than an arbitrary env map so
            # MCP callers cannot select or overwrite another profile's home.
            home_name, home_path = runtime_home
            if home_name not in home_environment_names():
                raise PermissionError("Runtime home variable is not provider-owned")
            environment[home_name] = home_path
        if include_agent_proxy:
            add_agent_proxy(environment, self._agent_proxy_environment)
        if not include_passthrough_env:
            self.environment_runtime.apply_agent(environment, agent_profile or "")
        return environment

    def _prepare_exec_command(self, key: str, arguments: list[str]) -> list[str]:
        self.command_policy.check(key, arguments)
        prefix = self.command_policy.command_prefix(key, self._ordinary_exec_commands)
        rule = self.command_policy.rules.get(key)
        identity = rule.builtin if rule else Path(prefix[0]).name.casefold().removesuffix(".exe")
        # Aliases/custom prefixes must not bypass credential-output guards.
        for builtin in ("git", "gh"):
            original = self._exec_commands.get(builtin)
            if original and Path(original[0]).resolve() == Path(prefix[0]).resolve():
                identity = builtin
        lowered = [value.casefold() for value in [*prefix[1:], *arguments]]
        if identity == "git" and any(value in _SENSITIVE_GIT_COMMANDS for value in lowered):
            raise execution_denied("CREDENTIAL_OUTPUT_BLOCKED",
                "Credential plumbing commands are blocked because they can print keyring secrets",
                "直接输出凭据的 Git 命令被拒绝；普通开发操作仍可使用 Git/GCM。")
        if identity == "gh" and lowered[:2] == ["auth", "token"]:
            raise execution_denied(
                "CREDENTIAL_OUTPUT_BLOCKED",
                "gh auth token is blocked because it prints a secret",
                "此直接调用会输出凭据；请使用无需返回 token 的开发操作。",
            )
        return [*prefix, *arguments]

    def _execution_working_directory(self, cwd: str | Path) -> Path:
        """Select an existing exec cwd without widening a delegated context.

        Relative requests retain the established workspace jail contract.
        Absolute external requests use current, non-approval static exec rules;
        this selects a start directory, not an operating-system sandbox.
        """
        raw = "." if cwd is None or str(cwd) == "" else str(cwd)
        if not self._is_absolute_request(raw):
            return self.jail.resolve(raw, must_exist=True, expect="directory")
        if not is_native_absolute_path(raw):
            raise WorkspaceSecurityError("Working directory must be a native absolute path without parent components")
        # A scoped grant/context must never escape to another static rule.
        if isinstance(self.jail, ContextJail):
            return self.jail.resolve(
                self.jail.relative(Path(raw)), must_exist=True, expect="directory"
            )
        try:
            relative = self.jail.relative(Path(raw))
        except WorkspaceSecurityError:
            pass
        else:
            return self.jail.resolve(relative, must_exist=True, expect="directory")
        decision = self.access_policy.authorize(raw, "exec")
        if decision.requires_approval:
            raise PermissionError("This working directory requires explicit external access approval")
        if decision.rule_path is None:
            raise PermissionError("No enabled static exec rule covers this working directory")
        reserved = (self.execution_record_root,) if self.execution_record_root is not None else ()
        if self.runtime_store is not None: reserved=(*reserved,self.runtime_store.root)
        context = AccessContext(decision.rule_path, "exec", lambda: self.access_policy,
                                protected_roots=reserved)
        jail = ContextJail(context)
        return jail.resolve(jail.relative(decision.path), must_exist=True, expect="directory")

    def _validated_exec_request(
        self, command: str, args: list[str] | None, cwd: str
    ) -> tuple[str, list[str], Path, list[str]]:
        if not self.allow_exec:
            raise execution_denied(
                "EXEC_DISABLED",
                "Command execution is disabled; restart with --allow-exec",
                "SAFE/DEV 执行总开关未开放；按需切换 DEV 并重启 MCP，修改命令预设不会开启执行。",
            )
        if not isinstance(command, str):
            raise TypeError("command must be text")
        key = self.command_policy.request_key(command)
        self.command_policy.check_entry(key)
        if not self.command_policy.unrestricted and key not in self._ordinary_exec_commands:
            self.command_policy.command_prefix(key, self._ordinary_exec_commands)
        arguments = args or []
        if not isinstance(arguments, list) or len(arguments) > 256:
            raise ValueError("args must be a list with at most 256 entries")
        if any(
            not isinstance(value, str) or "\x00" in value or len(value) > 8192
            for value in arguments
        ):
            raise ValueError("Each command argument must be bounded text without NUL bytes")
        working_directory = self._execution_working_directory(cwd)
        return key, arguments, working_directory, self._prepare_exec_command(key, arguments)

    def run_command(
        self,
        command: str,
        args: list[str] | None = None,
        cwd: str = ".",
        timeout_seconds: int = 60,
        max_output_bytes: int = DEFAULT_COMMAND_OUTPUT_BYTES,
    ) -> dict[str, Any]:
        if self.execution_sink is not None and CURRENT_OPERATION.get() is None:
            return self.audited('run_command', cwd, lambda: self.run_command(
                command, args, cwd, timeout_seconds, max_output_bytes))
        key, _arguments, working_directory, prepared_command = self._validated_exec_request(
            command, args, cwd
        )
        timeout = _bounded_int(
            timeout_seconds, minimum=1, maximum=300, label="timeout_seconds"
        )
        maximum = _bounded_int(
            max_output_bytes,
            minimum=1,
            maximum=MAX_COMMAND_OUTPUT_BYTES,
            label="max_output_bytes",
        )
        sink = self.execution_sink
        context = CURRENT_OPERATION.get()
        process_context = sink.child(context) if sink is not None and context is not None else None
        def observe(phase: str, facts: dict[str, Any]) -> None:
            if sink is None or process_context is None:
                return
            if phase == 'output':
                sink.detail(process_context, facts['stream'], facts['text'])
            else:
                if phase == 'completed':
                    sink.finish_detail(process_context)
                sink.emit(process_context, 'process', phase, facts,
                          operation_outcome=self._observed_outcome(facts) if phase == 'completed' else 'pending')
        working_directory = self._execution_working_directory(working_directory)
        result = run_process_bounded(
            prepared_command,
            cwd=working_directory,
            env=self._execution_environment(),
            timeout_seconds=timeout,
            maximum_output=maximum,
            cancel_event=self._cancel_event(),
            observer=observe if process_context is not None else None,
        )
        if result["cancelled"]:
            raise JobCancelled("Command cancelled")
        return {
            "command": key,
            "cwd": self._managed_cwd_label(working_directory),
            "policy": "guarded-development",
            **result,
        }

    def start_process(
        self,
        command: str,
        args: list[str] | None = None,
        cwd: str = ".",
        max_runtime_seconds: int = 3600,
        output_limit_bytes: int = DEFAULT_MANAGED_OUTPUT_BYTES,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if self.execution_sink is not None and CURRENT_OPERATION.get() is None:
            return self.audited('start_process', cwd, lambda: self.start_process(
                command, args, cwd, max_runtime_seconds, output_limit_bytes,idempotency_key))
        key, _arguments, working_directory, prepared = self._validated_exec_request(
            command, args, cwd
        )
        fingerprint = hashlib.sha256(json.dumps([key,prepared,str(working_directory),
            max_runtime_seconds,output_limit_bytes],sort_keys=True).encode()).hexdigest()
        if idempotency_key is not None:
            if self.runtime_store is None:
                raise ValueError('Durable process idempotency requires enabled runtime persistence')
            previous=self.runtime_store.lookup_intent(idempotency_key,'process_start',fingerprint)
            if previous is not None:
                return {**self.process_status(previous),'reused':True}
        return self._start_managed_process_prepared(
            key,
            prepared,
            working_directory,
            max_runtime_seconds=max_runtime_seconds,
            output_limit_bytes=output_limit_bytes,
            include_passthrough_env=True,
            durable_key=idempotency_key,
            durable_fingerprint=fingerprint,
        )

    def _persist_process(self, record: _ManagedProcess) -> None:
        self._runtime_try(lambda: self._save_runtime_process(record, force=True))

    def _report_process_callback_error(self, record: _ManagedProcess, exc: BaseException) -> None:
        self._record_audit_safely(tool="agent_finalize", relative_path=record.cwd,
            success=False, duration_ms=0, error_type=type(exc).__name__)

    def _start_managed_process_prepared(self, *args, **kwargs) -> dict[str, Any]:
        token = self.processes.reserve()
        try:
            result = self._spawn_managed_process_prepared(*args, slot_token=token, **kwargs)
            if result.get('reused'):self.processes.release(token)
            return result
        except BaseException:
            self.processes.release(token)
            raise

    def _spawn_managed_process_prepared(
        self,
        command_key: str,
        prepared: list[str],
        working_directory: Path,
        *,
        max_runtime_seconds: int,
        output_limit_bytes: int,
        include_passthrough_env: bool = True,
        profile_credential_env: str | None = None,
        agent_profile: str | None = None,
        environment_overrides: Mapping[str, str] | None = None,
        runtime_home: str | None = None,
        stdin_enabled: bool = True,
        policy_root: Path | None = None,
        owner: str = "process",
        slot_token: object,
        agent_proxy: bool = False,
        agent_launch_context: Mapping[str, Any] | None = None,
        windows_home_preflight_policy: str = "none",
        execution_observer: AgentObserver | None = None,
        durable_key: str | None = None,
        durable_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        registered_prefix = self._checked_launch_prefix(command_key, prepared, owner)
        working_directory = self._launch_working_directory(
            command_key, prepared, registered_prefix, working_directory, owner, policy_root)
        runtime = _bounded_int(
            max_runtime_seconds,
            minimum=1,
            maximum=86_400,
            label="max_runtime_seconds",
        )
        output_limit = _bounded_int(
            output_limit_bytes,
            minimum=4096,
            maximum=MAX_MANAGED_OUTPUT_BYTES,
            label="output_limit_bytes",
        )
        rules = profile_rules_for_command(command_key)
        if runtime_home is not None and rules.home_env_name is None:
            raise PermissionError("This agent provider has no runtime home")
        environment = self._execution_environment(
            include_passthrough_env=include_passthrough_env,
            profile_credential_env=profile_credential_env,
            agent_profile=agent_profile,
            overrides=environment_overrides,
            runtime_home=(rules.home_env_name, runtime_home) if runtime_home is not None else None,
            include_agent_proxy=owner == "agent_run" and agent_proxy,
        )
        cwd_label = self._managed_cwd_label(working_directory)
        runtime_context = (
            launch_metadata(
                registered_prefix, environment, cwd=working_directory,
                rules=rules, profile_home=runtime_home,
            )
            if owner == "agent_run" else None
        )
        process_id = uuid.uuid4().hex
        record_launch = self._launch_recorder(runtime_context, cwd_label)
        if runtime_context is not None:
            runtime_context.update(agent_launch_context or {})
            runtime_context["launch_id"] = process_id
            if rules.home_env_name is not None:
                runtime_home_preflight(runtime_context, windows_home_preflight_policy,
                                       runtime_home, rules, record_launch)
        record_launch("prepared")
        self._check_cancelled()
        runtime_authority=self._runtime_scope(cwd_label,operation='process_output',
            target=working_directory,command=command_key,descendants=False)
        if self.runtime_store is not None and owner=='process':
            intent=self._runtime_process_intent(process_id,command_key,cwd_label,runtime,
                authority=runtime_authority)
            previous=self.runtime_store.reserve_task('process',process_id,intent,durable_key,durable_fingerprint)
            if previous is not None:
                return {**self.process_status(previous),'reused':True}
        record = self.processes.launch(Launch(
            process_id=process_id, command_key=command_key, argv=prepared,
            cwd=working_directory, cwd_label=cwd_label, environment=environment,
            output_limit=output_limit, max_runtime_seconds=runtime, owner=owner,
            stdin_enabled=stdin_enabled,
            prepare=lambda record: self._prepare_launched_record(
                record, runtime_authority, execution_observer),
            spawn_failed=lambda exc: self._launch_failed(owner, process_id, exc, record_launch),
            setup_failed=lambda exc: self._launch_failed(owner, process_id, exc, None),
        ), slot_token)
        record_launch("spawned")
        if owner=='process':self._runtime_try(lambda:self._save_runtime_process(record,force=True))
        result = process_status(record)
        if runtime_context is not None:
            result["runtime_context"] = runtime_context
        return result

    def _checked_launch_prefix(self, command_key: str, prepared: list[str], owner: str) -> list[str]:
        if not self.allow_exec:
            raise execution_denied(
                "EXEC_DISABLED",
                "Command execution is disabled; restart with --allow-exec",
                "SAFE/DEV 执行总开关未开放；按需切换 DEV 并重启 MCP，修改命令预设不会开启执行。",
            )
        registered_prefix = (
            self._agent_only_commands.get(command_key) or self._exec_commands.get(command_key)
            if owner == "agent_run" else self.command_policy.command_prefix(command_key, self._ordinary_exec_commands)
        )
        if not registered_prefix:
            raise PermissionError("Prepared command is not registered by this server")
        if (
            not isinstance(prepared, list)
            or len(prepared) < len(registered_prefix)
            or prepared[: len(registered_prefix)] != registered_prefix
            or len(prepared) > len(registered_prefix) + 256
            or any(
                not isinstance(value, str)
                or "\x00" in value
                or len(value) > 32_768
                for value in prepared
            )
        ):
            raise PermissionError("Prepared command does not match its registered executable")
        return registered_prefix

    def _launch_working_directory(
        self, command_key: str, prepared: list[str], registered_prefix: list[str],
        working_directory: Path, owner: str, policy_root: Path | None,
    ) -> Path:
        if not isinstance(working_directory, Path):
            raise TypeError("working_directory must be a Path")
        if owner != "agent_run":
            checked = self._prepare_exec_command(command_key, prepared[len(registered_prefix):])
            if checked != prepared:
                raise PermissionError("Prepared command no longer matches its registered executable")
        # Defence in depth: re-resolve the directory through a jail before
        # spawning, so a caller cannot hand over a path that passed an earlier
        # check but no longer resolves safely.  A whitelisted agent cwd is
        # re-checked against its own authorized root instead of the workspace;
        # the caller must already have authorized that root for this run.
        if owner == "agent_run":
            containing_jail = (
                self.jail if policy_root is None else WorkspaceJail(policy_root, create=False)
            )
            return containing_jail.resolve(
                containing_jail.relative(working_directory), must_exist=True, expect="directory"
            )
        return self._execution_working_directory(working_directory)

    def _launch_recorder(
        self, runtime_context: dict[str, Any] | None, cwd_label: str,
    ) -> Callable[..., None]:
        launch_started = time.perf_counter()

        def record_launch(state: str, error_type: str | None = None) -> None:
            if runtime_context is not None:
                self._record_audit_safely(
                    tool="agent_launch",
                    relative_path=cwd_label,
                    success=state not in {"spawn_failed", "preflight_blocked"},
                    duration_ms=(time.perf_counter() - launch_started) * 1000,
                    state=state,
                    error_type=error_type,
                    runtime_context=runtime_context,
                )

        return record_launch

    def _prepare_launched_record(
        self, record: _ManagedProcess, runtime_authority: Any,
        execution_observer: AgentObserver | None,
    ) -> None:
        record.runtime_authority=runtime_authority
        if record.owner=='process' and self.runtime_store is not None:
            record.persistence_callback=lambda:self._runtime_try(lambda:self._save_runtime_process(record))
        parent = execution_observer.context if execution_observer is not None else CURRENT_OPERATION.get()
        if self.execution_sink is not None and parent is not None:
            try:
                record.observation = ProcessObserver(self.execution_sink, parent,
                    process_id=record.process_id, owner=record.owner, program=record.command,
                    provider=execution_observer.provider if execution_observer is not None else None)
                record.observation.started()
            except Exception as exc:
                self.execution_sink.store.note_failure(type(exc).__name__)
        if execution_observer is not None:
            execution_observer.started()

    def _launch_failed(
        self, owner: str, process_id: str, exc: BaseException,
        record_launch: Callable[..., None] | None,
    ) -> None:
        if owner=='process':self._runtime_launch_failed('process',process_id,type(exc).__name__)
        if record_launch is not None:
            record_launch("spawn_failed", type(exc).__name__)

    def process_status(self, process_id: str) -> dict[str, Any]:
        try:return process_status(self.processes.get_public(process_id))
        except FileNotFoundError:
            if self.runtime_store is None:raise
            return self._runtime_process_status(process_id)

    def list_processes(self, include_exited: bool = True) -> dict[str, Any]:
        statuses = [process_status(record) for record in self.processes.public_records()]
        truncated=False
        if self.runtime_store is not None and include_exited:
            page=self.runtime_store.list('process',limit=128)
            known={s['process_id'] for s in statuses}
            truncated=page['next_offset'] is not None
            for saved in page['items']:
                if saved['id'] not in known and saved['metadata'].get('owner')=='process':
                    try:statuses.append(self._runtime_process_status(saved['id']))
                    except PermissionError:continue
        if not include_exited:
            statuses = [status for status in statuses if status["running"]]
        statuses.sort(key=lambda item: item["started_at"], reverse=True)
        return {
            "processes": statuses,
            "count": len(statuses),
            "max_active_processes": MAX_MANAGED_PROCESSES,
            "active_slots": self.processes.slots.active_count,
            "history_retention_seconds": PROCESS_HISTORY_SECONDS,
            "max_retained_processes": MAX_PROCESS_HISTORY,
            "max_retained_output_bytes": MAX_PROCESS_HISTORY_BYTES,
            **({'truncated':truncated} if self.runtime_store is not None else {}),
        }

    def process_output(
        self,
        process_id: str,
        stream: str = "both",
        max_bytes: int = DEFAULT_COMMAND_OUTPUT_BYTES,
        after_bytes: int = 0,
    ) -> dict[str, Any]:
        try:self.processes.get_public(process_id)
        except FileNotFoundError:
            if self.runtime_store is None:raise
            if stream not in {'stdout','stderr','both'}:raise ValueError('Invalid output stream')
            maximum=_bounded_int(max_bytes,minimum=1,maximum=MAX_COMMAND_OUTPUT_BYTES,label='max_bytes')
            after=_bounded_int(after_bytes,minimum=0,maximum=MAX_MANAGED_OUTPUT_BYTES*1024,label='after_bytes')
            return self._runtime_process_output(process_id,stream,maximum,after)
        return self._process_output(process_id, stream, max_bytes, after_bytes)

    def _process_output(
        self,
        process_id: str,
        stream: str = "both",
        max_bytes: int = DEFAULT_COMMAND_OUTPUT_BYTES,
        after_bytes: int = 0,
    ) -> dict[str, Any]:
        if stream not in {"stdout", "stderr", "both"}:
            raise ValueError("stream must be stdout, stderr, or both")
        maximum = _bounded_int(
            max_bytes, minimum=1, maximum=MAX_COMMAND_OUTPUT_BYTES, label="max_bytes"
        )
        after = _bounded_int(after_bytes, minimum=0, maximum=MAX_MANAGED_OUTPUT_BYTES * 1024, label="after_bytes")
        return self.processes.output(process_id, stream, maximum, after)

    def process_input(
        self, process_id: str, input_text: str, close_stdin: bool = False
    ) -> dict[str, Any]:
        self._deny_historical_process_control(process_id)
        record = self.processes.get_public(process_id)
        bytes_sent = record.send_input(input_text, close_stdin)
        return {
            **process_status(record),
            "bytes_sent": bytes_sent,
            "stdin_closed": record.stdin_closed,
        }

    def _managed_cwd_label(self, working_directory: Path) -> str:
        """Bounded display label for a managed process working directory.

        A whitelisted agent cwd legitimately sits outside the workspace, so
        this must not raise.  It also must not leak an absolute path into the
        audit log, which records only bounded relative labels.
        """

        try:
            return self.jail.relative(working_directory)
        except WorkspaceSecurityError:
            return f"<policy>/{working_directory.name}"

    @staticmethod
    def _is_absolute_request(value: str) -> bool:
        windows = PureWindowsPath(str(value).replace("/", "\\"))
        return bool(windows.drive or windows.root or windows.is_absolute())

    def _agent_cwd_operation(self, sandbox: str) -> str:
        """Agents need the same file capability their sandbox will use.

        A browse rule therefore never hosts an agent: it grants listing only.
        Running the agent itself is not treated as `exec`, because the command
        template is server-owned and confined to this directory rather than an
        arbitrary caller-supplied command line.
        """

        return "read" if sandbox == "read-only" else "write"

    def _authorize_agent_cwd(self, cwd: str, sandbox: str) -> tuple[str, str | None]:
        """Return the stored cwd and, for whitelisted paths, its rule root."""

        raw = "." if cwd is None or str(cwd) == "" else str(cwd)
        if not self._is_absolute_request(raw):
            resolved = self.jail.resolve(raw, must_exist=True, expect="directory")
            return self.jail.relative(resolved), None
        operation = self._agent_cwd_operation(sandbox)
        decision = self.access_policy.authorize(raw, operation)
        if decision.requires_approval:
            raise PermissionError(
                "This directory requires approval; request external access first"
            )
        root = decision.rule_path
        if root is None:
            raise PermissionError("No enabled access-policy rule covers this directory")
        relative = decision.path.relative_to(root).as_posix() or "."
        if root == self.jail.root:
            resolved = self.jail.resolve(relative, must_exist=True, expect="directory")
            return self.jail.relative(resolved), None
        scoped = WorkspaceJail(root, create=False)
        resolved = scoped.resolve(relative, must_exist=True, expect="directory")
        return scoped.relative(resolved), str(root)

    def _authorize_agent_runtime_home(self, profile: AgentProfile) -> Path | None:
        """Validate a profile-frozen runtime home without exposing it to callers."""

        rules = profile_rules(profile.provider)
        raw = rules.runtime_home(rules.options_of(profile))
        if raw is None:
            return None
        field = rules.home_field
        if rules.home_env_name is None:
            raise ValueError(f"Agent provider {profile.provider} cannot declare a runtime home")
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise ValueError(f"Agent profile {field} must be non-empty text")
        if not self._is_absolute_request(raw):
            raise ValueError(f"Agent profile {field} must be an absolute path")
        candidate = _canonical_target(raw)
        if candidate.parent == candidate:
            raise PermissionError(f"Agent profile {field} cannot be a filesystem root")
        if not candidate.is_dir():
            raise FileNotFoundError(f"Agent profile {field} must already exist")

        project_root = Path(__file__).resolve().parents[2]
        protected = (project_root, self.audit_directory, self.access_policy_path.parent)
        if self.runtime_store is not None: protected=(*protected,self.runtime_store.root)
        if self.execution_record_root is not None:
            protected = (*protected, self.execution_record_root)
        for reserved in protected:
            reserved_path = Path(reserved).resolve(strict=False)
            if (
                candidate == reserved_path
                or reserved_path in candidate.parents
                or candidate in reserved_path.parents
            ):
                raise PermissionError(
                    f"Agent profile {field} cannot contain server code, policy, or logs"
                )
        for name in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            value = os.environ.get(name)
            if not value:
                continue
            system_path = Path(value).resolve(strict=False)
            if candidate == system_path or system_path in candidate.parents:
                raise PermissionError(f"Agent profile {field} cannot be a system directory")
        for part in candidate.parts:
            if part.casefold() in _SENSITIVE_COMPONENTS:
                raise PermissionError(
                    f"Agent profile {field} contains a forbidden sensitive path component"
                )

        decision = self.access_policy.authorize(candidate, "write")
        if decision.requires_approval:
            raise PermissionError(
                f"Agent profile {field} requires a no-approval writable access-policy rule"
            )
        containing_jail = (
            self.jail
            if decision.rule_path == self.jail.root
            else WorkspaceJail(decision.rule_path, create=False)
        )
        relative = candidate.relative_to(decision.rule_path).as_posix() or "."
        return containing_jail.resolve(relative, must_exist=True, expect="directory")

    def _agent_working_directory(self, session: AgentSessionState) -> Path:
        """Resolve a session cwd, re-authorizing whitelisted roots every time."""

        if session.policy_root is None:
            return self.jail.resolve(session.cwd, must_exist=True, expect="directory")
        root = Path(session.policy_root)
        absolute = root if session.cwd == "." else root / session.cwd
        operation = self._agent_cwd_operation(session.sandbox)
        decision = self.access_policy.authorize(absolute, operation)
        if decision.requires_approval or decision.rule_path != root:
            raise PermissionError(
                "Agent working directory is no longer covered by its original "
                "access-policy rule"
            )
        scoped = WorkspaceJail(root, create=False)
        return scoped.resolve(session.cwd, must_exist=True, expect="directory")

    def _authorize_host_shell_session(
        self, session: AgentSessionState, profile: AgentProfile
    ) -> None:
        """Authorize the host-level shell capability at creation and each run."""

        rules = profile_rules(session.provider)
        if session.profile_options != rules.session_options(profile):
            raise PermissionError(f"{rules.host_shell_label} profile changed; create a new session")
        if not rules.host_shell(session.profile_options, session.sandbox):
            return
        if session.sandbox != "workspace-write":
            raise PermissionError(f"{rules.host_shell_label} requires workspace-write")
        if not self.allow_exec:
            raise PermissionError(f"{rules.host_shell_label} requires host command execution")
        if session.policy_root is not None:
            cwd = self._agent_working_directory(session)
            decision = self.access_policy.authorize(cwd, "exec")
            if decision.requires_approval or str(decision.rule_path) != session.policy_root:
                raise PermissionError("Agent working directory no longer allows exec")

    def _resolve_agent_option_path(
        self,
        session: AgentSessionState,
        raw_path: str,
        *,
        operation: str,
        must_exist: bool,
        expect: str,
    ) -> str:
        """Resolve one path-valued Agent option through the same static policy boundary."""

        working_directory = self._agent_working_directory(session)
        requested = (
            Path(raw_path)
            if self._is_absolute_request(raw_path)
            else working_directory / raw_path
        )
        decision = self.access_policy.authorize(str(requested), operation)
        if decision.requires_approval:
            raise PermissionError(
                "Agent option path requires explicit external approval"
            )
        root = decision.rule_path
        if root is None:
            raise PermissionError("Agent option path is not covered by access policy")
        scoped = self.jail if root == self.jail.root else WorkspaceJail(root, create=False)
        try:
            relative = decision.path.relative_to(root).as_posix() or "."
        except ValueError as exc:
            raise WorkspaceSecurityError(
                "Agent option path escaped its authorized root"
            ) from exc
        return str(
            scoped.resolve(
                relative,
                must_exist=must_exist,
                expect=expect,
            )
        )

    def _prepare_agent_options(
        self,
        session: AgentSessionState,
        options: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Validate options for the session's provider; every path goes through policy."""

        rules = run_options(session.provider)
        normalized = rules.normalize(options)
        prepared = dict(normalized)
        for key, rule in rules.path_options.items():
            def resolve(path: str, rule=rule) -> str:
                return self._resolve_agent_option_path(
                    session, path, operation=rule.operation,
                    must_exist=rule.must_exist, expect=rule.expect)
            if rule.many:
                prepared[key] = tuple(resolve(path) for path in normalized.get(key, ()))
            elif key in normalized:
                prepared[key] = resolve(normalized[key])
        return prepared

    def agent_session_create(
        self,
        profile: str = default_profile(),
        cwd: str = ".",
        sandbox: str = "workspace-write",
        options: Mapping[str, Any] | None = None,
        use_proxy: bool = False,
    ) -> dict[str, Any]:
        return self.agent_sessions.agent_session_create(profile, cwd, sandbox, options, use_proxy)

    def agent_session_attach(
        self,
        conversation_ref: str,
        profile: str = default_profile(),
        sandbox: str = "workspace-write",
        options: Mapping[str, Any] | None = None,
        use_proxy: bool = False,
    ) -> dict[str, Any]:
        return self.agent_sessions.agent_session_attach(conversation_ref, profile, sandbox, options, use_proxy)

    def _session_proxy_enabled(self, requested: bool) -> bool:
        if self.agent_proxy_mode == "always":
            return bool(self._agent_proxy_environment)
        if self.agent_proxy_mode == "selective":
            if not isinstance(requested, bool):
                raise TypeError("use_proxy must be a boolean")
            return requested and bool(self._agent_proxy_environment)
        return False

    @staticmethod
    def _agent_session_payload(session: AgentSessionState) -> dict[str, Any]:
        return AgentSessions.agent_session_payload(session)

    def _get_agent_session(self, session_id: str) -> AgentSessionState:
        return self.agent_sessions.get_agent_session(session_id)

    def _evict_agent_session_cache_locked(self) -> int:
        return self.agent_sessions.evict_agent_session_cache_locked()

    def agent_session_list(self) -> dict[str, Any]:
        return self.agent_sessions.agent_session_list()

    def agent_session_inspect(self, session_id: str) -> dict[str, Any]:
        return self.agent_sessions.agent_session_inspect(session_id)

    def agent_session_close(self, session_id: str) -> dict[str, Any]:
        return self.agent_sessions.agent_session_close(session_id)

    def agent_run_start(
        self,
        session_id: str,
        prompt: str,
        options: Mapping[str, Any] | None = None,
        run_action: str = "continue",
        max_runtime_seconds: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self.agent_run_starter.agent_run_start(session_id, prompt, options, run_action, max_runtime_seconds, idempotency_key)

    def _agent_run_start_locked(
        self,
        session: AgentSessionState,
        prompt: str,
        options: Mapping[str, Any] | None = None,
        run_action: str = "continue",
        max_runtime_seconds: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self.agent_run_starter.agent_run_start_locked(session, prompt, options, run_action, max_runtime_seconds, idempotency_key)

    def _reauthorize_attached_session(self, session: AgentSessionState) -> bool:  # True: changed outside tc
        if session.conversation_ref is None:
            return False
        record = self._require_agent_catalog().authorize_attachment(self.agent_source_policy, session.conversation_ref)
        if (
            record["provider"] != session.provider
            or record["native_session_id"] != session.native_session_id
            or record["source_id"] != session.source_id
        ):
            raise PermissionError("Attached agent session binding is stale or changed")
        # Re-derive the working directory the same way attach did, so a policy
        # change that moved or revoked the rule is caught here rather than
        # silently resuming somewhere else.
        raw_cwd = record.get("cwd_absolute") or record.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd:
            raise PermissionError("Attached agent session binding is stale or changed")
        try:
            stored_cwd, policy_root = self._authorize_agent_cwd(raw_cwd, session.sandbox)
        except (PermissionError, WorkspaceSecurityError, FileNotFoundError) as exc:
            raise PermissionError(
                "Attached agent working directory is no longer authorized"
            ) from exc
        if stored_cwd != session.cwd or policy_root != session.policy_root:
            raise PermissionError("Attached agent session binding is stale or changed")
        return session.conversation_mark not in (None, record["file_mark"])

    def _get_agent_run(self, session_id: str, run_id: str, *, for_control: bool = False) -> tuple[AgentSessionState, AgentRunState]:
        return self.agent_run_queries.get_agent_run(session_id, run_id, for_control=for_control)

    @staticmethod
    def _append_agent_event(run: AgentRunState, event: NormalizedEvent | None) -> None:
        return AgentRunRefresher.append_agent_event(run, event)

    def _update_agent_native_binding(
        self, session: AgentSessionState, run: AgentRunState
    ) -> None:
        return self.agent_run_refresh.update_agent_native_binding(session, run)

    def _refresh_agent_run(self, session: AgentSessionState, run: AgentRunState) -> dict[str, Any]:
        return self.agent_run_refresh.refresh_agent_run(session, run)

    @staticmethod
    def _agent_outcomes(run: AgentRunState, status: dict[str, Any]) -> dict[str, Any]:
        return AgentRunRefresher.agent_outcomes(run, status)

    def _agent_run_payload(
        self,
        session: AgentSessionState,
        run: AgentRunState,
        status: dict[str, Any],
    ) -> dict[str, Any]:
        return self.agent_run_refresh.agent_run_payload(session, run, status)

    def _flush_manual_protocol(self, run: AgentRunState) -> None:
        return self.agent_approval_runtime.flush_manual_protocol(run)

    def agent_approval_list(self, session_id: str, run_id: str) -> dict[str, Any]:
        return self.agent_approval_runtime.agent_approval_list(session_id, run_id)

    def agent_approval_respond(self, session_id: str, run_id: str,
                               approval_id: str, decision: str) -> dict[str, Any]:
        return self.agent_approval_runtime.agent_approval_respond(session_id, run_id, approval_id, decision)

    def agent_run_inspect(self, session_id: str, run_id: str) -> dict[str, Any]:
        return self.agent_run_queries.agent_run_inspect(session_id, run_id)

    def agent_run_events(
        self,
        session_id: str,
        run_id: str,
        after_seq: int = 0,
        limit: int = 100,
        max_bytes: int = 64 * 1024,
        wait_ms: int = 0,
    ) -> dict[str, Any]:
        return self.agent_run_queries.agent_run_events(session_id, run_id, after_seq, limit, max_bytes, wait_ms)

    def agent_run_result(
        self, session_id: str, run_id: str, max_bytes: int = 64 * 1024
    ) -> dict[str, Any]:
        return self.agent_run_queries.agent_run_result(session_id, run_id, max_bytes)

    def agent_run_cancel(self, session_id: str, run_id: str, reason: str = "") -> dict[str, Any]:
        return self.agent_run_queries.agent_run_cancel(session_id, run_id, reason)

    def stop_process(self, process_id: str, force: bool = False) -> dict[str, Any]:
        self._deny_historical_process_control(process_id)
        self.processes.get_public(process_id)
        return self.processes.stop(process_id, force)

    def stop_all_processes(self) -> None:
        self.processes.stop_all()

    def shutdown(self) -> None:
        """Stop managed work without waiting on uncooperative background threads."""

        self.processes.close()
        self._grant_reaper_stop.set()
        if self._grant_reaper is not None and self._grant_reaper.is_alive():
            self._grant_reaper.join(timeout=1)
        self.agent_sessions.shutdown()
        if self.jobs is not None:
            self.jobs.shutdown(wait_seconds=2.0)
        self.media.clear()
        self.artifacts.clear()
        self.stop_all_processes()
        if self._owns_execution_store and self.execution_store is not None:
            self.execution_store.close()
        if self.runtime_store is not None:
            self.runtime_store.close()
