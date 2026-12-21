"""Frozen wire vocabulary for the local web control plane, API v1.

Everything the browser may rely on lives here: envelope fields, stable error
codes, state enums, ID formats and how they relate, timestamps, revisions,
generations and the three cursor kinds.  DTO shapes are in ``schemas``.

Rules that the shapes alone cannot express:

* Every timestamp is UTC ISO 8601 with a ``Z`` suffix.  Durations are integer
  milliseconds in ``*_ms`` fields.  The browser localizes for display.
* ``config_revision``, ``server_revision``, ``generation``, ``event_id`` and
  ``page_cursor`` are opaque.  Clients compare them for equality and echo
  them back; they never parse, order or do arithmetic on them.
* ``stream_seq`` is the only integer cursor.  It increases within one request
  but need not be contiguous; a gap exists only when the server reports one.
* ``request_id`` is the UI aggregate for one caller-visible request.  It is
  derived from exactly one primary internal ID, so the control plane keeps no
  second ID table.  Internal IDs that do not apply to a kind are ``null``.
* ``config_revision`` is a digest of the configuration stores, not a counter;
  ``server_revision`` is a digest of ``config_revision`` and ``generation``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Mapping

API_BASE = "/api/v1"
SCHEMA_VERSION = 1

# ---------------------------------------------------------------- envelope

ENVELOPE_FIELDS = ("schema_version", "trace_id", "server_revision", "generated_at",
                   "data_source", "data", "warnings", "errors")
# ``fixture`` must never be served silently in production; the UI shows a banner.
DATA_SOURCES = ("live", "fixture")
WRITE_HEADERS = ("X-TianCheng-UI-Nonce", "Idempotency-Key")

# -------------------------------------------------------------- UI session
#
# The control plane serves its own page with the per-start nonce in a
# ``<meta>`` tag.  The page proves it was served by this process by posting the
# nonce to ``SESSION_ROUTE``; the reply sets an HttpOnly, SameSite=Strict
# cookie without Max-Age, so it ends with the browser or the process.  Every
# other ``/api/v1`` call needs that cookie (SSE included, no custom header);
# writes also need the nonce header and an Idempotency-Key.  The nonce never
# appears in a URL, a JSON body, a log line or an SSE frame.
SESSION_ROUTE = "/api/v1/session"
# The live cookie name appends ``_<port>``: browsers share cookies across ports.
SESSION_COOKIE = "tc_ui_session"
NONCE_META_NAME = "tiancheng-ui-nonce"
NONCE_DELIVERY = ("html_meta",)
SESSION_IDLE_SECONDS = 30 * 60
SESSION_MAX_SECONDS = 12 * 60 * 60

# ------------------------------------------------------------------ states

SERVICE_STATES = ("starting", "running", "stopping", "stopped", "failed", "unknown")
CONNECTION_STATES = ("unverified", "verified", "partial", "failed", "unknown")
# ``not_captured`` is deliberately absent: no backend produces it as a request
# state.  It only describes a result (``RESULT_AVAILABILITY``), e.g. a
# completed request whose body the capture mode did not keep.
REQUEST_STATES = ("accepted", "running", "completed", "failed", "cancel_requested", "cancelled",
                  "timeout", "interrupted", "outcome_unknown", "expired")
TERMINAL_REQUEST_STATES = frozenset(REQUEST_STATES) - {"accepted", "running", "cancel_requested"}
# Why a request is in its state; the only values ``state_reason`` may take,
# each with the states it may accompany.  Denial and waiting for approval are
# reasons, not states: a denied call ``failed`` and an agent run that waits for
# approval is still ``running`` in the backend (``needs_approval`` mirrors it).
STATE_REASONS: dict[str, tuple[str, ...]] = {
    "waiting_approval": ("accepted", "running"),
    "access_denied": ("failed",),
    "exit_code_nonzero": ("failed",),
    "execution_error": ("failed",),
    "server_restart": ("interrupted", "outcome_unknown"),
    "launch_outcome_unconfirmed": ("outcome_unknown",),
    "outcome_not_recorded": ("outcome_unknown",),
    "unrecognized_backend_state": ("outcome_unknown",),
}
VALUE_STATES = ("active", "next_start", "pending_restart", "runtime_unknown")
RESULT_AVAILABILITY = ("available", "pending", "expired", "unavailable", "not_captured")
LIFECYCLE_OPERATION_STATES = ("accepted", "in_progress", "succeeded", "failed", "timeout", "unknown")
CHANGE_SET_STATES = ("prepared", "committed", "partially_committed", "expired", "cancelled", "conflicted")
APPROVAL_STATES = ("pending", "approved", "denied", "expired", "withdrawn")
STORAGE_STATES = ("healthy", "degraded", "read_only", "unavailable", "disabled", "unknown")
LAUNCH_STATES = ("running", "ended", "unknown")
CHECK_STATES = ("ready", "warning", "missing", "failed", "unknown", "not_checked")
# States that need ``reason_code`` and ``observed_at`` next to them.
UNKNOWN_STATES = frozenset({"unknown", "outcome_unknown", "runtime_unknown"})

REQUEST_KINDS = ("agent_run", "job", "process", "tool_call", "access_request")
ORIGINS = ("mcp", "local_admin", "supervisor", "unknown")
RISKS = ("low", "medium", "high")
APPLY_MODES = ("immediate", "new_session", "next_cleanup", "next_start", "per_grant", "not_applicable")
SETTING_SCOPES = ("service_instance", "host", "agent_profile", "connection_profile", "install")
SOURCE_KINDS = ("local_config", "defaults", "builtin", "secret_store", "policy_file",
                "environment", "runtime", "install")
CAPABILITY_LEVELS = ("allowed", "limited", "per_grant", "off", "high_risk", "not_enforceable", "independent")
REDACTIONS = ("none", "partial", "full")
PLATFORMS = ("windows", "linux")
SECRET_KINDS = ("tunnel_runtime_secret", "control_plane_api_key", "provider_credential_ref")
NATIVE_ACCEPTANCE = ("verified", "not_verified", "not_applicable")
FEATURE_STATUSES = ("available", "experimental", "unavailable", "planned")
PATH_SENSITIVITY = ("display_only", "local_identity", "sensitive")
ACTIVE_CONFIG_STATES = ("readable", "runtime_unknown")
CONNECTION_NODE_IDS = ("local_service", "tunnel_client", "tunnel", "mcp_roundtrip", "agent_runtime")
CAPABILITY_DOMAINS = ("files", "git", "commands", "agent", "external_paths",
                      "execution_environment", "file_exchange")
BACKEND_PROFILES = ("SAFE", "DEV")
VALUE_TYPES = ("bool", "int", "duration_seconds", "bytes", "string", "enum", "list",
               "url", "path", "secret", "summary")
CHANGE_ORIGINS = ("settings", "presets", "connection")
# Result of re-reading the stores after commit; never inferred from the write.
RECEIPT_READBACK = ("verified", "mismatch", "unreadable")
FILE_CHANGE_ACTIONS = ("updated", "created", "unchanged")
SEVERITIES = ("info", "warning", "error")
PAGES = ("setup", "home", "connect", "presets", "requests", "settings")
LIFECYCLE_ACTIONS = ("start", "stop", "restart", "check")
REQUEST_ACTIONS = ("inspect", "read_result", "cancel", "respond_approval", "start_new_request")
TIMELINE_PHASES = ("received", "permission_checked", "waiting_approval", "running", "result")
TIMELINE_STATES = ("done", "current", "pending", "failed", "skipped")
RUN_EVENT_TYPES = ("status", "message", "tool_use", "output", "approval", "error", "result")
RUN_EVENT_CHANNELS = ("summary", "detail")
APPROVAL_KINDS = ("agent_command", "agent_file_change", "agent_network", "agent_permission", "external_access")
APPROVAL_DECISIONS = ("accept", "accept_for_session", "decline", "cancel")
UI_SESSION_MODES = ("same_origin_cookie",)
CANDIDATE_ORIGINS = ("recent", "auto_detected")
CANDIDATE_ASSESSMENTS = ("ok", "archive", "inside_service_source", "too_broad", "missing")
# Platform capability baseline vocabulary (Windows vs DE Linux).
PATH_SEMANTICS = ("windows_drive", "posix")
PERMISSION_MODELS = ("windows_acl", "posix_mode")
LINK_POLICIES = ("reject_symlink_and_junction", "reject_symlink")
PROCESS_TREE_MODELS = ("job_object", "process_group")
HOST_SHELL_BOUNDARIES = ("disabled", "not_isolated")
MEDIA_COMPUTE = ("cpu", "gpu", "unknown")
# Both live responses and fixtures use these; neither platform claims native acceptance.
PLATFORM_BASELINES: dict[str, dict[str, Any]] = {
    "windows": {"platform": "windows", "path_semantics": "windows_drive", "case_sensitive_paths": False,
                "permission_model": "windows_acl", "link_policy": "reject_symlink_and_junction",
                "process_tree": "job_object", "posix_signals": False, "host_shell": "not_isolated",
                "os_sandbox": False, "media_compute": "unknown", "native_acceptance": "not_verified",
                "native_acceptance_note": "网页控制面尚未完成 Windows 干净环境验收。"},
    "linux": {"platform": "linux", "path_semantics": "posix", "case_sensitive_paths": True,
              "permission_model": "posix_mode", "link_policy": "reject_symlink", "process_tree": "process_group",
              "posix_signals": True, "host_shell": "not_isolated", "os_sandbox": False, "media_compute": "cpu",
              "native_acceptance": "not_verified",
              "native_acceptance_note": "尚未完成原生 Linux 验收。Windows 和 WSL 的测试结果仅适用于各自环境。"},
}
CAPABILITY_REASONS = (
    "read_only_phase", "service_not_running", "persistence_disabled", "platform_unsupported",
    "not_implemented", "planned", "policy_forbids", "privilege_expansion_blocked",
    "provider_not_installed", "not_configured",
)

# Additional connection observation reasons; no current-runtime identity is inferred from a configured path.
CONNECTION_REASONS = ("local_service_not_probed", "client_path_only", "next_start_client_unavailable",
                      "agent_not_checked")

# Why a dashboard or storage value the control plane could not read is null.
# ``0``, ``[]`` or ``false`` are returned only after a completed query; an
# unreadable value is null with one of these next to it, never a default.
UNKNOWN_VALUE_REASONS = (
    "active_snapshot_unavailable",     # the service exposes no active configuration snapshot
    "approvals_not_observable",        # pending external grants live in service memory only
    "request_history_not_connected",   # the control plane does not read request records yet
    "persistence_disabled",            # history is off in the configuration that was read
    "storage_not_initialized",         # the history database has not been created yet
    "storage_unreadable",              # the history database exists but could not be read
    "tool_calls_not_recorded",         # execution records are off, so synchronous calls are counted nowhere
    "request_index_behind",            # the request index has not caught up with the execution records
    "execution_records_unreadable",    # execution records or their index could not be read
    "execution_records_incomplete",    # a write, read or eviction gap in the records may reach today
)
# Why the history store confirmed it cannot admit work (``admission_ready=false``);
# the literals ``RuntimeStore.health`` emits.  An unread store is null instead.
STORAGE_ADMISSION_REASONS = ("record_capacity", "database_capacity", "closed")
# The only ``PresetState.reason_code`` values a response may carry.
PRESET_STATE_REASONS = (
    "not_configured",                  # first run: no backend configuration yet
    "service_not_running",             # nothing is active; next_start may still match
    "active_snapshot_unavailable",     # running, but nothing ties a preset to the generation
    "profile_not_inspectable",         # the control plane does not read the Tunnel profile
    "runtime_switches_not_located",    # the Linux runtime capability declaration is not located yet
    "preset_unmatched",                # the backend switches match no preset exactly
    "grants_without_exec",             # external grants on, workspace exec off: no preset, may still exec
)
# The backend switches each preset stands for: ``(allow_exec, allow_external_grants,
# command preset)``.  The command preset does not matter while exec is off.
PRESET_BACKENDS = {"safe": (False, False, None), "workspace": (True, False, "balanced"),
                   "controlled": (True, True, "balanced"), "expert": (True, True, "elevated")}
COMMAND_PRESETS = ("minimal", "balanced", "elevated", "unrestricted")


def match_preset(allow_exec: bool, grants: bool, command_preset: str) -> tuple[str | None, str | None]:
    """Exact match of switches that were actually read: ``(preset_id, reason_code)``.

    External grants can approve ``mode=exec`` without ``allow_exec``, so grants
    without exec is not the safe preset and gets a reason of its own.
    """

    if command_preset not in COMMAND_PRESETS:
        raise ValueError("unknown command preset")
    for preset_id, (exec_on, grants_on, preset) in PRESET_BACKENDS.items():
        if (allow_exec, grants) == (exec_on, grants_on) and preset in (None, command_preset):
            return preset_id, None
    return None, "grants_without_exec" if grants and not allow_exec else "preset_unmatched"

# ------------------------------------------------------- backend mapping

# Backend state literals -> API request state.  Sources: jobs.JobRecord,
# agent run lifecycle, execution_events.OUTCOMES, RuntimeStore recovery and
# grants.ExternalGrantManager (pending requests live in memory only).
BACKEND_REQUEST_STATES: dict[str, dict[str, str]] = {
    "job": {"queued": "accepted", "starting": "accepted", "running": "running",
            "succeeded": "completed", "failed": "failed", "cancelled": "cancelled",
            "interrupted": "interrupted", "outcome_unknown": "outcome_unknown", "expired": "expired"},
    "agent_run": {"queued": "accepted", "starting": "accepted", "running": "running",
                  "completed": "completed", "succeeded": "completed", "failed": "failed",
                  "cancelled": "cancelled", "timed_out": "timeout", "timeout": "timeout",
                  "interrupted": "interrupted", "outcome_unknown": "outcome_unknown", "expired": "expired"},
    "execution_outcome": {"pending": "running", "succeeded": "completed", "failed": "failed",
                          "denied": "failed", "timed_out": "timeout", "cancelled": "cancelled",
                          "unknown": "outcome_unknown"},
    "access_request": {"pending": "accepted", "approved": "completed", "cancelled": "cancelled",
                       "expired": "expired"},
    # Managed process status (``process_manager.process_status``) plus the
    # recovery literals; ``exited`` is refined by its exit code.
    "process": {"starting": "accepted", "running": "running", "exited": "completed",
                "timed_out": "timeout", "stopped": "cancelled", "interrupted": "interrupted",
                "outcome_unknown": "outcome_unknown", "expired": "expired"},
}
# Backend literals whose meaning survives only as a ``state_reason``.
BACKEND_STATE_REASONS: dict[tuple[str, str], str] = {
    ("execution_outcome", "denied"): "access_denied",
    ("execution_outcome", "unknown"): "outcome_not_recorded",
    ("access_request", "pending"): "waiting_approval",
}


def map_request_state(source: str, backend_state: str, *, cancel_requested: bool = False,
                      exit_code: int | None = None) -> tuple[str, str | None]:
    """Translate one backend state into ``(state, state_reason)``.

    Unknown literals never pass through raw.  An agent run with pending
    approvals keeps its own state; callers add ``waiting_approval`` for it.
    A process that ``exited`` completed only with exit code 0; without a
    recorded code its outcome is unknown.
    """

    state = BACKEND_REQUEST_STATES[source].get(backend_state)
    if state is None:
        return "outcome_unknown", "unrecognized_backend_state"
    if (source, backend_state) == ("process", "exited"):
        if type(exit_code) is not int:
            return "outcome_unknown", "outcome_not_recorded"
        if exit_code != 0:
            return "failed", "exit_code_nonzero"
    reason = BACKEND_STATE_REASONS.get((source, backend_state))
    if cancel_requested and state in {"accepted", "running"}:
        return "cancel_requested", None
    return state, reason

# ----------------------------------------------------------------- IDs

_HEX = r"[0-9a-f]{32}"
ID_PATTERNS: dict[str, re.Pattern[str]] = {name: re.compile(pattern + r"\Z") for name, pattern in {
    "trace_id": rf"trc_{_HEX}",
    "instance_id": r"inst_[0-9a-f]{24}",
    "generation": rf"gen_{_HEX}",
    "config_revision": rf"cfg_{_HEX}",
    "server_revision": rf"srv_{_HEX}",
    "request_id": rf"req_(run|job|proc|call|grant)_{_HEX}",
    "session_id": rf"sess_{_HEX}",
    "run_id": rf"run_{_HEX}",
    # One tc start (an execution-records run folder) and one writing process in it.
    "launch_id": rf"launch_{_HEX}",
    "attempt_id": rf"attempt_{_HEX}",
    "job_id": rf"job_{_HEX}",
    "process_id": _HEX,
    "invocation_id": _HEX,
    "grant_request_id": _HEX,
    "approval_id": rf"approval_{_HEX}",
    "change_set_id": rf"chg_{_HEX}",
    "receipt_id": rf"rcpt_{_HEX}",
    "operation_id": rf"op_{_HEX}",
    "event_id": r"ev_[0-9a-f]{8}_[0-9]{1,19}",
    "page_cursor": r"pc_[A-Za-z0-9_-]{1,4096}",
}.items()}

# kind -> (primary internal field, request_id token, fields that must be set,
# fields that must be null).  ``invocation_id`` is optional for every kind
# except ``tool_call``: it names the MCP call that created the object when known.
REQUEST_ID_RELATIONS: dict[str, dict[str, Any]] = {
    "agent_run": {"primary": "run_id", "token": "run", "required": ("session_id", "run_id"),
                  "null": ("job_id", "process_id", "grant_request_id")},
    "job": {"primary": "job_id", "token": "job", "required": ("job_id",),
            "null": ("session_id", "run_id", "process_id", "grant_request_id")},
    "process": {"primary": "process_id", "token": "proc", "required": ("process_id",),
                "null": ("session_id", "run_id", "job_id", "grant_request_id")},
    "tool_call": {"primary": "invocation_id", "token": "call", "required": ("invocation_id",),
                  "null": ("session_id", "run_id", "job_id", "process_id", "grant_request_id")},
    "access_request": {"primary": "grant_request_id", "token": "grant", "required": ("grant_request_id",),
                       "null": ("session_id", "run_id", "job_id", "process_id")},
}
INTERNAL_ID_FIELDS = ("session_id", "run_id", "job_id", "process_id", "invocation_id", "grant_request_id")


def request_id_for(kind: str, primary_id: str) -> str:
    relation = REQUEST_ID_RELATIONS[kind]
    if not ID_PATTERNS[relation["primary"]].fullmatch(primary_id):
        raise ValueError("primary id does not match its kind")
    return f"req_{relation['token']}_{primary_id.rsplit('_', 1)[-1]}"


def parse_request_id(request_id: str) -> tuple[str, str]:
    """Return ``(kind, primary_internal_id)``; the inverse of ``request_id_for``."""

    if not ID_PATTERNS["request_id"].fullmatch(request_id):
        raise ValueError("invalid request_id")
    _, token, raw = request_id.split("_", 2)
    kind = next(k for k, r in REQUEST_ID_RELATIONS.items() if r["token"] == token)
    prefix = {"run_id": "run_", "job_id": "job_"}.get(REQUEST_ID_RELATIONS[kind]["primary"], "")
    return kind, prefix + raw

# ---------------------------------------------------------------- time

_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{3})?Z\Z")


def utc_timestamp(value: datetime | float) -> str:
    moment = (datetime.fromtimestamp(value, timezone.utc) if isinstance(value, (int, float))
              else value.astimezone(timezone.utc))
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def is_utc_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not _UTC.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True

# ----------------------------------------------------------- revisions
#
# There is no aggregate revision counter in the stores, and the TUI, CLI and
# hand edits all write them directly, so ``config_revision`` digests what is on
# disk: each source contributes the SHA-256 of its bytes, or ``None`` when the
# file does not exist.  A source that exists but cannot be read leaves the
# revision unknown (``null``) rather than guessing.  Whitespace-only edits
# change the revision; that costs a spurious conflict, never a silent overwrite.
# Secrets (``envFile``, Tunnel keys) are not sources: settings never commit
# them, and their digests would only invite offline guessing.
CONFIG_REVISION_SOURCES = (
    "launcher_defaults", "launcher_local", "access_policy", "command_policy",
    "agent_profiles", "agent_sources", "workspace_override",
)
_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")


def config_revision_for(digests: Mapping[str, str | None]) -> str:
    if set(digests) != set(CONFIG_REVISION_SOURCES):
        raise ValueError("config revision needs exactly the registered sources")
    if any(d is not None and not _SHA256_HEX.fullmatch(d) for d in digests.values()):
        raise ValueError("source digests must be lowercase SHA-256 or None")
    canonical = json.dumps([[name, digests[name]] for name in CONFIG_REVISION_SOURCES], separators=(",", ":"))
    return "cfg_" + hashlib.sha256(b"tiancheng-config-revision/1\n" + canonical.encode()).hexdigest()[:32]


def server_revision_for(config_revision: str | None, generation: str | None) -> str:
    """Changes whenever either input changes, including to or from ``None``."""

    canonical = json.dumps([config_revision, generation], separators=(",", ":"))
    return "srv_" + hashlib.sha256(b"tiancheng-server-revision/1\n" + canonical.encode()).hexdigest()[:32]

# ------------------------------------------------------------ settings
#
# The only setting IDs the API may name.  ``catalog``: settings_admin already
# emits the descriptor.  ``reserved``: the SettingsCoordinator adds it; the
# fact already exists elsewhere (command policy file; on Windows the Tunnel
# profile's MCP command, on DE Linux the runtime JSON ``capabilities`` flags).
# Host shell is not a setting of its own: it is ``allow_exec`` plus an
# ``elevated``/``unrestricted`` command preset.
SETTING_IDS: dict[str, str] = {
    **dict.fromkeys((
        "instance.workspace", "instance.defaultProfile", "instance.healthBaseUrl",
        "instance.interactiveTimeoutSeconds", "instance.doctorBeforeStart", "instance.openWebUiOnStart",
        "host.python", "host.tunnelClient", "host.profileDir", "host.agentProfilesPath",
        "execution.environment.mode", "execution.environment.allow", "execution.environment.deny",
        "media.images", "media.exports", "media.attachments.mode",
        "connection.proxy.http", "connection.proxy.https", "agent.proxy.mode",
        "records.persistence.enabled", "records.persistence.metadata_seconds",
        "records.persistence.result_seconds", "records.persistence.database_bytes",
        "records.observability.mode", "agent.profiles",
    ), "catalog"),
    **dict.fromkeys((
        "execution.command_policy.preset", "connection.profile.allow_exec",
        "connection.profile.allow_external_grants", "connection.profile.allow_policy_hot_reload",
    ), "reserved"),
}

# -------------------------------------------------------------- events

EVENT_TOPICS = ("runtime", "config", "requests", "approvals", "health")
EVENT_TYPES = {
    "runtime.state_changed": "runtime", "runtime.health_changed": "runtime",
    "tunnel.state_changed": "runtime", "config.prepare_expired": "config",
    # Any change to the configuration sources, from whichever entry; not a commit.
    "config.revision_changed": "config",
    "config.committed": "config", "request.received": "requests",
    "request.permission_checked": "requests", "request.running": "requests",
    "request.result_available": "requests", "request.cancel_requested": "requests",
    "request.state_unknown": "requests", "request.event_appended": "requests",
    "approval.created": "approvals", "approval.resolved": "approvals",
    "storage.health_changed": "health", "event_gap": None,
}
GAP_REASONS = ("retention_evicted", "control_plane_restarted", "generation_changed",
               "client_too_slow", "capture_disabled", "unknown")

# --------------------------------------------------------------- errors

ERROR_CATEGORIES = ("input", "config", "lifecycle", "permission", "run", "storage", "security", "internal")

# code -> (category, http_status, retryable, default message)
ERROR_CODES: dict[str, tuple[str, int, bool, str]] = {
    "INVALID_REQUEST": ("input", 400, False, "请求格式不正确。"),
    "UNSUPPORTED_SCHEMA_VERSION": ("input", 400, False, "页面与服务的接口版本不一致，请刷新页面。"),
    "UNKNOWN_ROUTE": ("input", 404, False, "接口不存在。"),
    "UNKNOWN_SETTING": ("input", 404, False, "设置项不存在。"),
    "INVALID_PATH": ("input", 400, False, "路径不可用或不在允许范围内。"),
    "INVALID_CURSOR": ("input", 400, False, "分页或事件位置已失效，请重新载入。"),
    "CONFIG_REVISION_CONFLICT": ("config", 409, True, "配置已被其他入口更新，请重新载入后再预览。"),
    "CONFIG_VALIDATION_FAILED": ("config", 422, False, "变更未通过校验。"),
    "CHANGE_SET_NOT_FOUND": ("config", 404, False, "变更预览不存在。"),
    "CHANGE_SET_EXPIRED": ("config", 409, True, "变更预览已过期，请重新预览。"),
    "CONFIG_PARTIAL_FAILURE": ("config", 500, False, "部分配置域未能写入，已提交与未提交的范围见详情。"),
    "PENDING_RESTART": ("config", 409, False, "有尚未生效的变更，需要先重启服务。"),
    "SERVICE_NOT_RUNNING": ("lifecycle", 409, False, "服务未运行。"),
    "SERVICE_ALREADY_RUNNING": ("lifecycle", 409, False, "服务已在运行。"),
    "LIFECYCLE_BUSY": ("lifecycle", 409, True, "上一次启动或停止尚未结束。"),
    "EXECUTION_OWNER_CONFLICT": ("lifecycle", 409, False, "已有另一个服务实例占用此工作区，不能再启动一个。"),
    "SERVICE_START_FAILED": ("lifecycle", 500, True, "服务启动失败。"),
    "SERVICE_STOP_TIMEOUT": ("lifecycle", 504, True, "服务未在时限内停止，当前状态未知。"),
    "RUNTIME_UNKNOWN": ("lifecycle", 503, True, "暂时无法读取运行状态。"),
    "GENERATION_MISMATCH": ("lifecycle", 409, True, "服务已重启，请刷新后再操作。"),
    "ACCESS_DENIED": ("permission", 403, False, "当前权限预设不允许此操作。"),
    "GRANT_REQUIRED": ("permission", 403, False, "需要先在本机批准外部目录授权。"),
    "APPROVAL_REQUIRED": ("permission", 403, False, "需要先完成审批。"),
    "CAPABILITY_UNAVAILABLE": ("permission", 403, False, "此功能当前不可用，原因见能力说明。"),
    "PRIVILEGE_EXPANSION_BLOCKED": ("permission", 403, False, "扩大权限的变更不能通过网页提交。"),
    "REQUEST_NOT_FOUND": ("run", 404, False, "请求不存在或已被清理。"),
    "RUN_NOT_FOUND": ("run", 404, False, "运行记录不存在。"),
    "LAUNCH_NOT_FOUND": ("run", 404, False, "这次 tc 启动的记录不存在或已被清理。"),
    "RUN_NOT_RESUMABLE": ("run", 409, False, "该运行无法继续，只能查看或发起新请求。"),
    "RUN_NOT_CANCELLABLE": ("run", 409, False, "该运行已结束，不能取消。"),
    "JOB_EXPIRED": ("run", 410, False, "任务记录已过期。"),
    "RESULT_GONE": ("run", 410, False, "结果已过保留期，无法取回。"),
    "RESULT_NOT_CAPTURED": ("run", 404, False, "当时的记录模式没有保存结果。"),
    "APPROVAL_NOT_FOUND": ("run", 404, False, "审批不存在。"),
    "APPROVAL_ALREADY_RESOLVED": ("run", 409, False, "审批已处理。"),
    "APPROVAL_SCOPE_MISMATCH": ("run", 409, False, "审批不属于这个运行。"),
    "STATE_NOT_READY": ("storage", 503, True, "持久化存储尚未就绪。"),
    "STATE_DISABLED": ("storage", 409, False, "未开启任务持久化，没有历史记录。"),
    "STATE_READ_ONLY": ("storage", 503, False, "持久化存储为只读，不能创建新任务。"),
    "STATE_CAPACITY_EXCEEDED": ("storage", 507, False, "持久化容量已满，需要等待清理或调整预算。"),
    "STATE_CORRUPT": ("storage", 500, False, "持久化存储校验失败，原文件已保留。"),
    "SESSION_REQUIRED": ("security", 401, True, "管理会话不存在，请重新打开页面。"),
    "SESSION_EXPIRED": ("security", 401, True, "管理会话已过期，请重新打开页面。"),
    "NONCE_INVALID": ("security", 403, False, "页面凭证无效，请从本机启动器重新打开。"),
    "ORIGIN_REJECTED": ("security", 403, False, "请求来源不被允许。"),
    "IDEMPOTENCY_KEY_REQUIRED": ("security", 400, False, "写请求缺少幂等键。"),
    "IDEMPOTENCY_CONFLICT": ("security", 409, False, "幂等键已用于另一个操作。"),
    "SECRET_READ_FORBIDDEN": ("security", 403, False, "密钥只能写入或替换，不能读取。"),
    "RATE_LIMITED": ("security", 429, True, "请求过于频繁，请稍后再试。"),
    "INTERNAL_ERROR": ("internal", 500, True, "服务内部错误，详情已写入本机诊断日志。"),
}
# The only keys an error may carry in ``details``; values are scalars or lists
# of scalars.  This keeps environment, argv, paths and secrets out of errors.
ERROR_DETAIL_KEYS = frozenset({
    "expected_revision", "actual_revision", "setting_id", "request_id", "change_set_id",
    "receipt_id", "approval_id", "expected_generation", "actual_generation", "capability",
    "reason", "limit", "committed_domains", "uncommitted_domains", "validation",
})

WARNING_CODES = {
    "TUNNEL_ID_NOT_READ": "控制面不运行 tunnel-client，Tunnel ID 请在 tc 中查看。",
    "SECRET_STATUS_UNKNOWN": "密钥状态未知；控制面未能完整读取密钥来源，不代表未保存。",
    "RUNTIME_UNKNOWN_ACTIVE": "服务未运行，当前生效值未知；下次启动值仍可查询。",
    "EVENTS_MAY_BE_MISSING": "实时事件可能有缺失，已按快照重新同步。",
    "PERSISTENCE_DISABLED": "未开启任务持久化，重启后历史不可查询。",
    "PLATFORM_NOT_NATIVELY_VERIFIED": "此平台尚未完成原生验收。",
    "HOST_SHELL_NOT_ISOLATED": "宿主 Shell 不受目录限制，没有操作系统级隔离。",
    "COMMAND_NETWORK_NOT_RESTRICTED": "命令内网络无法由路径白名单限制。",
    "WORKSPACE_NOT_OS_SANDBOX": "工作区模式不是操作系统级沙箱。",
    "FIXTURE_DATA": "当前显示的是样例数据，不是本机真实状态。",
    "REQUEST_HISTORY_PARTIAL": "外部目录申请、请求参数和事件时间线尚未接入。",
    "REQUEST_HISTORY_UNAVAILABLE": "历史库读不到，后台任务、本机进程和 Agent 运行只能从执行记录看到，状态可能不全。",
    "REQUEST_INDEX_BEHIND": "请求索引尚未追平执行记录，列表可能缺少最近的调用；空列表不代表没有历史。",
    "REQUEST_RECORDS_INCOMPLETE": "执行记录本身有缺失（采集丢失、损坏行或旧记录已清理），部分调用的状态可能未知。",
    "REQUEST_RECORDS_OFF": "未开启执行记录，同步工具调用不会列出，启动类调用可能显示为两行。",
    "REQUEST_RECORDS_UNREADABLE": "执行记录或请求索引读不到，同步工具调用暂时无法列出。",
}


def error_item(code: str, *, message: str | None = None, field: str | None = None,
               details: dict[str, Any] | None = None, retry_after_ms: int | None = None) -> dict[str, Any]:
    category, _, retryable, default = ERROR_CODES[code]
    details = dict(details or {})
    if set(details) - ERROR_DETAIL_KEYS:
        raise ValueError("error details contain keys outside the allowlist")
    return {"code": code, "category": category, "message": message or default,
            "retryable": retryable, "field": field, "details": details,
            "retry_after_ms": retry_after_ms}


def http_status(code: str) -> int:
    return ERROR_CODES[code][1]


def envelope(data: Any, *, trace_id: str, server_revision: str | None, generated_at: str,
             data_source: str = "live", warnings: list[dict[str, Any]] | None = None,
             errors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build one response.  Failures carry ``data: null`` and at least one error."""

    errors = list(errors or [])
    if errors and data is not None:
        raise ValueError("an error response carries no data")
    if data_source not in DATA_SOURCES:
        raise ValueError("unknown data source")
    return {"schema_version": SCHEMA_VERSION, "trace_id": trace_id, "server_revision": server_revision,
            "generated_at": generated_at, "data_source": data_source, "data": data,
            "warnings": list(warnings or []), "errors": errors}
