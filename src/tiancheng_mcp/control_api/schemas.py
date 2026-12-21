"""API v1 DTO shapes and a dependency-free validator.

Each DTO is a list of ``"name: type"`` lines.  Every key is always present;
a trailing ``?`` on the type means the value may be ``null``.  Types:

``str int bool any code ts`` · ``id:<name>`` (``contract.ID_PATTERNS``) ·
``enum:<NAME>`` (a tuple or dict in ``contract``) · ``ref:<Dto>`` ·
``list:<type>`` · ``map:<type>`` (string keys).

``secret`` marks a field whose value must always be ``null``: secrets are
write/replace only.  ``FIELD_NOTES`` records redaction and platform rules
that a reviewer should see next to the shape.
"""
from __future__ import annotations

import re
from typing import Any

from . import contract

DTOS_SOURCE: dict[str, list[str]] = {
    # ------------------------------------------------------------ envelope
    "Envelope": ["schema_version: int", "trace_id: id:trace_id", "server_revision: id:server_revision?",
                 "generated_at: ts", "data_source: enum:DATA_SOURCES", "data: any?",
                 "warnings: list:ref:Warning", "errors: list:ref:Error"],
    "Warning": ["code: enum:WARNING_CODES", "message: str", "field: str?"],
    "Error": ["code: enum:ERROR_CODES", "category: enum:ERROR_CATEGORIES", "message: str",
              "retryable: bool", "field: str?", "details: map:any", "retry_after_ms: int?"],
    "Failure": ["code: code", "message: str"],
    "PathDisplay": ["label: str", "path: str?", "sensitivity: enum:PATH_SENSITIVITY"],
    # -------------------------------------------------------- capabilities
    "ConfigCapability": ["catalog: bool", "prepare: bool", "commit: bool", "reason: enum:CAPABILITY_REASONS?"],
    "ActionCapability": ["read: bool", "actions: map:bool", "reason: enum:CAPABILITY_REASONS?"],
    "FeatureCapability": ["status: enum:FEATURE_STATUSES", "reason: enum:CAPABILITY_REASONS?"],
    "SecretCapability": ["write: bool", "replace: bool", "read: bool", "reason: enum:CAPABILITY_REASONS?"],
    "MediaCapabilities": ["images: ref:FeatureCapability", "attachment_imports: ref:FeatureCapability",
                          "file_exports: ref:FeatureCapability"],
    "Capabilities": ["dashboard: ref:ActionCapability", "environment: ref:ActionCapability",
                     "settings: ref:ConfigCapability", "presets: ref:ConfigCapability",
                     "connection: ref:ConfigCapability", "secrets: ref:SecretCapability",
                     "runtime: ref:ActionCapability", "requests: ref:ActionCapability",
                     "approvals: ref:ActionCapability", "diagnostics: ref:ActionCapability",
                     "events: ref:FeatureCapability", "runtime_history: ref:FeatureCapability",
                     "execution_history: ref:FeatureCapability", "agent_sessions: ref:FeatureCapability",
                     "media: ref:MediaCapabilities"],
    "PlatformCapabilities": ["platform: enum:PLATFORMS", "path_semantics: enum:PATH_SEMANTICS",
                             "case_sensitive_paths: bool", "permission_model: enum:PERMISSION_MODELS",
                             "link_policy: enum:LINK_POLICIES", "process_tree: enum:PROCESS_TREE_MODELS",
                             "posix_signals: bool", "host_shell: enum:HOST_SHELL_BOUNDARIES",
                             "os_sandbox: bool", "media_compute: enum:MEDIA_COMPUTE",
                             "native_acceptance: enum:NATIVE_ACCEPTANCE", "native_acceptance_note: str?"],
    # ------------------------------------------------------------ runtime
    "ServiceFact": ["state: enum:SERVICE_STATES", "reason_code: code?", "observed_at: ts"],
    "ConnectionFact": ["state: enum:CONNECTION_STATES", "reason_code: code?", "observed_at: ts"],
    "ActiveConfigFact": ["state: enum:ACTIVE_CONFIG_STATES", "reason_code: code?", "observed_at: ts"],
    "RuntimeSummary": ["service: ref:ServiceFact", "tunnel: ref:ConnectionFact",
                       "mcp_roundtrip: ref:ConnectionFact", "active_config: ref:ActiveConfigFact",
                       "generation: id:generation?"],
    "LastKnownRuntime": ["service_state: enum:SERVICE_STATES", "generation: id:generation?", "observed_at: ts"],
    "LifecycleOperation": ["operation_id: id:operation_id", "action: enum:LIFECYCLE_ACTIONS",
                           "state: enum:LIFECYCLE_OPERATION_STATES", "requested_at: ts", "finished_at: ts?",
                           "reason_code: code?", "generation_before: id:generation?",
                           "generation_after: id:generation?"],
    "Runtime": ["service: ref:ServiceFact", "tunnel: ref:ConnectionFact", "mcp_roundtrip: ref:ConnectionFact",
                "active_config: ref:ActiveConfigFact", "generation: id:generation?",
                "last_generation: id:generation?", "started_at: ts?", "last_known: ref:LastKnownRuntime?",
                "operation: ref:LifecycleOperation?"],
    # ---------------------------------------------------------- bootstrap
    "UiInfo": ["version: str", "sse_supported: bool"],
    "UiSession": ["mode: enum:UI_SESSION_MODES", "established: bool", "expires_at: ts?", "write_headers: list:str",
                  "nonce_delivery: enum:NONCE_DELIVERY", "handshake_route: str", "idle_timeout_ms: int"],
    "Instance": ["instance_id: id:instance_id", "platform: enum:PLATFORMS", "workspace: ref:PathDisplay?",
                 "setup_completed: bool"],
    "Bootstrap": ["api_base: str", "ui: ref:UiInfo", "ui_session: ref:UiSession", "instance: ref:Instance",
                  "runtime: ref:RuntimeSummary", "server_revision: id:server_revision?",
                  "config_revision: id:config_revision?", "capabilities: ref:Capabilities",
                  "platform_capabilities: ref:PlatformCapabilities", "retry_after_ms: int?"],
    # ---------------------------------------------------------- dashboard
    "PresetState": ["active_preset_id: code?", "next_start_preset_id: code?", "value_state: enum:VALUE_STATES",
                    "reason_code: code?"],
    "AttentionItem": ["code: code", "severity: enum:SEVERITIES", "message: str", "target_page: enum:PAGES",
                      "request_id: id:request_id?", "setting_id: str?"],
    "DashboardStats": ["since: ts", "requests: int?", "requests_reason: enum:UNKNOWN_VALUE_REASONS?",
                       "failed: int?", "failed_reason: enum:UNKNOWN_VALUE_REASONS?", "attention: int",
                       "pending_approvals: int?", "pending_approvals_reason: enum:UNKNOWN_VALUE_REASONS?"],
    "ReceiptSummary": ["receipt_id: id:receipt_id", "committed_at: ts", "label: str", "pending_restart: bool"],
    "Dashboard": ["runtime: ref:RuntimeSummary", "workspace: ref:PathDisplay?", "presets: ref:PresetState",
                  "pending_restart_count: int?", "pending_restart_reason: enum:UNKNOWN_VALUE_REASONS?",
                  "attention: list:ref:AttentionItem", "stats: ref:DashboardStats",
                  "recent_requests: list:ref:RequestSummary?", "recent_requests_reason: enum:UNKNOWN_VALUE_REASONS?",
                  "storage: ref:StorageHealth",
                  "last_receipt: ref:ReceiptSummary?"],
    # ------------------------------------------------- environment, connection
    "EnvironmentCheck": ["check_id: code", "label: str", "state: enum:CHECK_STATES", "required: bool",
                         "version: str?", "path: ref:PathDisplay?", "reason_code: code?", "explanation: str",
                         "checked_at: ts?"],
    "PathCandidate": ["path: ref:PathDisplay", "origin: enum:CANDIDATE_ORIGINS",
                      "assessment: enum:CANDIDATE_ASSESSMENTS", "note: str?"],
    "Environment": ["platform: enum:PLATFORMS", "checks: list:ref:EnvironmentCheck",
                    "workspace_candidates: list:ref:PathCandidate",
                    "tunnel_client_candidates: list:ref:PathCandidate",
                    "platform_capabilities: ref:PlatformCapabilities", "observed_at: ts"],
    "ConnectionNode": ["node_id: enum:CONNECTION_NODE_IDS", "label: str", "state: enum:CONNECTION_STATES",
                       "reason_code: code?", "checked_at: ts?", "version: str?", "path: ref:PathDisplay?",
                       "source: enum:SOURCE_KINDS?", "failure: ref:Failure?", "next_action: code?"],
    "ConnectionEdge": ["from_node: enum:CONNECTION_NODE_IDS", "to_node: enum:CONNECTION_NODE_IDS",
                       "state: enum:CONNECTION_STATES", "label: str?"],
    "SecretStatus": ["secret_kind: enum:SECRET_KINDS", "configured: bool", "length: int?",
                     "source: enum:SOURCE_KINDS?", "updated_at: ts?", "value: secret"],
    "Connection": ["tunnel_id: str?", "nodes: list:ref:ConnectionNode", "edges: list:ref:ConnectionEdge",
                   "secrets: list:ref:SecretStatus", "observed_at: ts"],
    # ------------------------------------------------------------- presets
    "CapabilityDescriptor": ["capability_id: code", "label: str", "description: str",
                             "domain: enum:CAPABILITY_DOMAINS", "preset_dependent: bool"],
    "CapabilityCell": ["level: enum:CAPABILITY_LEVELS", "detail: str?", "setting_id: str?"],
    "PresetBackend": ["profile: enum:BACKEND_PROFILES", "command_preset: code?", "grants: bool"],
    "CapabilityPreset": ["preset_id: code", "label: str", "description: str", "fit: str", "risk: enum:RISKS",
                         "recommended: bool", "backend: ref:PresetBackend",
                         "capabilities: map:ref:CapabilityCell", "warnings: list:ref:Warning"],
    "PresetOverride": ["override_id: code", "label: str", "description: str", "domain: enum:CAPABILITY_DOMAINS",
                       "risk: enum:RISKS", "sets: ref:CapabilityCell", "setting_id: setting_id",
                       "expands_privilege: bool", "commit: ref:ConfigCapability"],
    "PresetCatalog": ["capability_catalog: list:ref:CapabilityDescriptor", "presets: list:ref:CapabilityPreset",
                      "overrides: list:ref:PresetOverride", "state: ref:PresetState",
                      "config_revision: id:config_revision?"],
    # ------------------------------------------------------------ settings
    "SettingValue": ["value: any?", "display: str"],
    "SettingSource": ["kind: enum:SOURCE_KINDS", "label: str"],
    "SettingCategory": ["category_id: code", "label: str", "description: str"],
    "SettingDescriptor": ["id: setting_id", "category: code", "label: str", "scope: enum:SETTING_SCOPES",
                          "value_type: enum:VALUE_TYPES", "configured_value: ref:SettingValue?",
                          "active_value: ref:SettingValue?", "last_known_active_value: ref:SettingValue?",
                          "next_start_value: ref:SettingValue?", "value_state: enum:VALUE_STATES",
                          "source: ref:SettingSource", "precedence: list:enum:SOURCE_KINDS",
                          "apply_mode: enum:APPLY_MODES", "restart_required: bool",
                          "affects_existing_runs: bool", "risk: enum:RISKS", "depends_on: list:setting_id",
                          "prerequisites: list:str", "affects: list:str", "reset_target: ref:SettingValue?",
                          "legacy_entry: str?", "redacted: bool",
                          "validation_errors: list:ref:Failure", "explanation: str",
                          "platforms: list:enum:PLATFORMS", "commit: ref:ConfigCapability"],
    "SettingsCatalog": ["categories: list:ref:SettingCategory", "settings: list:ref:SettingDescriptor",
                        "active_config: ref:ActiveConfigFact", "config_revision: id:config_revision?"],
    # ------------------------------------------------- change set, receipt
    "SettingChange": ["setting_id: setting_id", "label: str", "before: ref:SettingValue?",
                      "after: ref:SettingValue?", "risk: enum:RISKS", "apply_mode: enum:APPLY_MODES",
                      "restart_required: bool", "reason: str?"],
    "Validation": ["valid: bool", "errors: list:ref:Failure", "warnings: list:ref:Warning"],
    "RollbackTarget": ["receipt_id: id:receipt_id?", "revision: id:config_revision", "label: str"],
    "ChangeSet": ["change_set_id: id:change_set_id", "origin: enum:CHANGE_ORIGINS",
                  "state: enum:CHANGE_SET_STATES", "base_revision: id:config_revision",
                  "next_revision: id:config_revision?", "created_at: ts", "expires_at: ts",
                  "changes: list:ref:SettingChange", "derived_changes: list:ref:SettingChange",
                  "affected_domains: list:code", "risk: enum:RISKS", "expands_privilege: bool",
                  "restart_required: bool", "apply_mode: enum:APPLY_MODES", "validation: ref:Validation",
                  "rollback_target: ref:RollbackTarget?", "idempotency_key_hash: sha256",
                  "commit: ref:ConfigCapability"],
    "FileChangeSummary": ["domain: code", "label: str", "action: enum:FILE_CHANGE_ACTIONS"],
    "BackupSummary": ["created: bool", "backup_id: code?", "retained_until: ts?"],
    "PartialFailure": ["committed_domains: list:code", "uncommitted_domains: list:code", "error: ref:Error"],
    "ConfigReceipt": ["receipt_id: id:receipt_id", "change_set_id: id:change_set_id",
                      "origin: enum:CHANGE_ORIGINS", "base_revision: id:config_revision",
                      "committed_revision: id:config_revision", "committed_at: ts",
                      "changes: list:ref:SettingChange", "changed_files_summary: list:ref:FileChangeSummary",
                      "backup_summary: ref:BackupSummary", "active_status: enum:VALUE_STATES",
                      "next_start_status: enum:RECEIPT_READBACK", "pending_restart: bool",
                      "partial_failure: ref:PartialFailure?", "rollback_available: bool"],
    # ------------------------------------------------------------ requests
    "RequestSummary": ["request_id: id:request_id", "kind: enum:REQUEST_KINDS", "session_id: id:session_id?",
                       "run_id: id:run_id?", "job_id: id:job_id?", "process_id: id:process_id?",
                       "invocation_id: id:invocation_id?", "grant_request_id: id:grant_request_id?",
                       "tool: code", "title: str", "origin: enum:ORIGINS", "caller_label: str?",
                       "agent_label: str?", "state: enum:REQUEST_STATES", "state_reason: enum:STATE_REASONS?",
                       "observed_at: ts", "created_at: ts", "updated_at: ts", "finished_at: ts?",
                       "duration_ms: int?", "result_availability: enum:RESULT_AVAILABILITY",
                       "generation: id:generation?", "needs_approval: bool"],
    "RequestPage": ["items: list:ref:RequestSummary", "next_cursor: id:page_cursor?", "snapshot_time: ts",
                    "total_estimate: int?"],
    # ------------------------------------------------------------ launches
    "Launch": ["launch_id: id:launch_id", "kind: enum:ORIGINS", "state: enum:LAUNCH_STATES",
               "end_reason: code?", "closed_by: code?", "started_at: ts?", "ended_at: ts?",
               "attempts: int", "reconnects: int", "requests: int", "failed: int", "incomplete: bool"],
    "LaunchAttempt": ["attempt_id: id:attempt_id", "origin: enum:ORIGINS", "state: enum:LAUNCH_STATES",
                      "started_at: ts?", "ended_at: ts?", "shutdown_incomplete: bool"],
    "RecordStorage": ["measured_at: ts", "total_bytes: int", "warn_total_bytes: int", "runs: int",
                      "attempts: int", "legacy_producers: int", "oldest_run_at: ts?", "auto_cleanup: bool",
                      "warnings: list:code"],
    "LaunchPage": ["items: list:ref:Launch", "total: int", "legacy_requests: int",
                   "storage: ref:RecordStorage?", "snapshot_time: ts"],
    "LaunchDetail": ["launch: ref:Launch", "attempts: list:ref:LaunchAttempt",
                     "requests: list:ref:RequestSummary", "requests_truncated: bool"],
    "DisplayParam": ["label: str", "value: str", "redacted: bool"],
    "TimelineStep": ["phase: enum:TIMELINE_PHASES", "state: enum:TIMELINE_STATES", "at: ts?", "note: str?"],
    "ResultInfo": ["availability: enum:RESULT_AVAILABILITY", "size_bytes: int?", "expires_at: ts?",
                   "reason_code: code?"],
    "StreamPosition": ["available_from_seq: int", "next_seq: int", "has_more: bool"],
    "RequestDetail": ["summary: ref:RequestSummary", "parameters: list:ref:DisplayParam",
                      "timeline: list:ref:TimelineStep", "result: ref:ResultInfo",
                      "approvals: list:ref:Approval", "actions: list:enum:REQUEST_ACTIONS",
                      "events: ref:StreamPosition", "redaction: enum:REDACTIONS"],
    "RunEvent": ["request_id: id:request_id", "stream_seq: int", "type: enum:RUN_EVENT_TYPES",
                 "occurred_at: ts", "generation: id:generation?", "channel: enum:RUN_EVENT_CHANNELS",
                 "level: enum:SEVERITIES", "text: str?", "truncated: bool"],
    "StreamGap": ["from_seq: int", "to_seq: int", "reason: enum:GAP_REASONS"],
    "RunEventPage": ["request_id: id:request_id", "events: list:ref:RunEvent", "available_from_seq: int",
                     "next_seq: int", "has_more: bool", "cursor_gap: ref:StreamGap?"],
    "Approval": ["approval_id: id:approval_id?", "grant_request_id: id:grant_request_id?",
                 "request_id: id:request_id", "session_id: id:session_id?", "run_id: id:run_id?",
                 "approval_kind: enum:APPROVAL_KINDS", "state: enum:APPROVAL_STATES", "summary: str",
                 "created_at: ts", "expires_at: ts?", "resolved_at: ts?",
                 "decision_options: list:enum:APPROVAL_DECISIONS", "observed_at: ts"],
    "ApprovalList": ["items: list:ref:Approval", "snapshot_time: ts"],
    # ------------------------------------------------------- events (SSE)
    "EventGap": ["from_event_id: id:event_id?", "to_event_id: id:event_id?", "reason: enum:GAP_REASONS"],
    "ControlEvent": ["event_id: id:event_id", "topic: enum:EVENT_TOPICS?", "type: enum:EVENT_TYPES",
                     "occurred_at: ts", "instance_generation: id:generation?", "request_id: id:request_id?",
                     "stream_seq: int?", "data: map:any", "gap: ref:EventGap?"],
    # -------------------------------------------------- storage, diagnostics
    "StorageHealth": ["enabled: bool", "state: enum:STORAGE_STATES", "reason_code: code?",
                      "admission_ready: bool?", "admission_reason: code?", "records_used: int?",
                      "records_max: int?", "database_bytes_used: int?", "database_bytes_max: int?",
                      "result_bytes_used: int?", "result_bytes_max: int?", "recovered_tasks: int?",
                      "last_error_code: code?", "metadata_retention_seconds: int?",
                      "result_retention_seconds: int?", "observed_at: ts"],
    "DiagnosticCheck": ["check_id: code", "label: str", "state: enum:CHECK_STATES", "reason_code: code?",
                        "observed_at: ts?", "target_page: enum:PAGES?"],
    "Versions": ["tiancheng: str", "python: str?", "platform: enum:PLATFORMS", "tunnel_client: str?"],
    "DiagnosticSummary": ["overall: enum:CHECK_STATES", "checks: list:ref:DiagnosticCheck",
                          "versions: ref:Versions", "observed_at: ts"],
}

# Rules a reviewer must see beside the shape; enforced in ``check_invariants``.
FIELD_NOTES: dict[str, str] = {
    "Envelope.data_source": "fixture 只允许开发模式显式开启；生产不得静默回退到 fixture。",
    "Envelope.server_revision": "控制面事实快照标识，config_revision 或 generation 变化时一定变化；只比较相等。",
    "PathDisplay.path": "sensitivity=sensitive 时必须为 null；local_identity 只在本机页面显示。",
    "SecretStatus.value": "恒为 null；密钥只能写入或替换。",
    "SecretCapability.read": "恒为 false。",
    "SettingDescriptor.active_value": "仅在服务运行且快照可读时有值；否则 null 且 value_state=runtime_unknown。",
    "SettingDescriptor.last_known_active_value": "最近一次有证据的运行值，只作历史参考，不能冒充 active_value。",
    "SettingDescriptor.redacted": "为 true 时所有 SettingValue.value 为 null，只保留 display。",
    "SettingDescriptor.platforms": "只在列出的平台上存在；页面不能把一端的值套到另一端。",
    "SettingSource.label": "来源说明，不含原始配置路径。",
    "RequestSummary.tool": "调用方看到的 MCP 工具名，作为日志主语显示；不是浏览器可调用的接口。",
    "RequestSummary.request_id": "由主内部 ID 派生，见 contract.REQUEST_ID_RELATIONS。",
    "RequestSummary.state_reason": "只取 contract.STATE_REASONS 登记的值，且只能伴随登记的状态；拒绝执行是 failed + access_denied。",
    "RequestSummary.needs_approval": "为 true 当且仅当 state_reason=waiting_approval；后端 run 在等审批时仍是 running。历史库持久化时不保留审批，读历史库得到的请求一律为 false。",
    "RequestSummary.generation": "服务代；历史库自己的 generation 与控制面的服务代不是同一个值，对不上时为 null，不做换算。",
    "RequestSummary.origin": "历史库不记录来源时为 unknown，不按创建入口推断；caller_label、invocation_id 同理为 null。",
    "RequestSummary.title": "只说明请求的类型（如“后台任务：image_read”“本机进程”），不含命令、参数或 prompt。",
    "RequestSummary.finished_at": "优先使用来源记录的结束时间；缺失时，expired 采用历史到期时间，其他终态沿用最后写入时间表示终态记录时间，均不证明实际执行结束时刻。",
    "RequestSummary.duration_ms": "job 仅在已开始且结束可确认时使用自身执行耗时，未开始或结果未知时不把排队及恢复等待算作执行；其他类型仅按来源记录的真实起止时间计算，不用最后写入时间推导运行耗时。",
    "Launch.end_reason": "stopped（菜单停止）、window_closed（关窗口）、failed、abandoned（没来得及收尾，事后由维护补记）等；未结束时为 null。",
    "Launch.closed_by": "sweeper 表示这次启动没有自己收尾，是之后的维护检查代为封存的。",
    "Launch.reconnects": "MCP 进程重启（断线重连）的次数：MCP 尝试数减一。",
    "Launch.requests": "这次启动里收到的工具调用数，来自执行记录索引；历史库里的任务不计入。",
    "Launch.incomplete": "有尝试没正常收尾、记录有读取问题或运行封面不可读时为 true。",
    "LaunchPage.legacy_requests": "旧版平铺布局里的工具调用数，它们不属于任何一次启动。",
    "LaunchDetail.requests": "这次启动的工具调用，新的在前，最多 200 条。",
    "RequestPage.next_cursor": "游标绑定本轮记录范围；新插入不加入本轮，已返回记录的更新不影响续页；尚未返回的记录被更新或删除时返回 INVALID_CURSOR/request_history_changed，须重新载入。",
    "UiSession.nonce_delivery": "nonce 只写在控制面自己返回的 HTML meta 中，握手 POST 后换成 HttpOnly cookie；不进 URL、JSON、日志或 SSE。",
    "SettingDescriptor.id": "只能取 contract.SETTING_IDS 登记的 ID；reserved 项由 SettingsCoordinator 补齐描述。",
    "RunEvent.text": "脱敏后的摘要，单条上限 12 KiB；完整输出按需用 REST 读取。",
    "RunEvent.stream_seq": "单个请求内递增但不保证连续；缺口只以服务端 cursor_gap 为准。",
    "ControlEvent.data": "只含脱敏摘要，不含密钥、签名 URL、凭据或完整命令。",
    "PlatformCapabilities.native_acceptance": "Windows/WSL 结果不能替代 DE Linux 原生验收。",
    "ChangeSet.idempotency_key_hash": "只回显幂等键的 SHA-256，不回显原文。",
    "ConfigReceipt.changed_files_summary": "只列配置域和动作，不含文件路径或配置正文。",
    "PresetState.active_preset_id": "只有与运行 generation 绑定的证据才能填；配置文件只证明 next_start，缺证据时为 null 且 value_state=runtime_unknown。",
    "PresetState.next_start_preset_id": "后端开关与某个预设完全一致才填；对不上时为 null，reason_code 说明原因。",
    "PresetBackend.grants": "外部授权可批准 mode=exec，且不要求父服务 allow_exec；开启 grants 即可能含执行，没有单独的开关。",
    "Dashboard.pending_restart_count": "只有读到生效快照并完成比较才返回数字；否则 null，pending_restart_reason 说明原因。",
    "Dashboard.recent_requests": "只有完成查询才返回列表（可为空）；读不到时为 null，recent_requests_reason 说明原因。",
    "DashboardStats.pending_approvals": "只有观察到服务端待审批才返回数字；否则 null，pending_approvals_reason 说明原因。",
    "StorageHealth.admission_ready": "按所读配置预算检查历史库的结果，不代表服务当前的接纳能力；false 只表示已确认不满足，admission_reason 取 STORAGE_ADMISSION_REASONS；读不到时为 null，admission_reason 取 UNKNOWN_VALUE_REASONS。unknown/unavailable 不得报告 true；reason_code 为 storage_not_initialized/storage_unreadable 时必须为 null，且 admission_reason 与 reason_code 一致。",
    "StorageHealth.enabled": "所读 next_start 配置的持久化开关，不代表服务当前生效值；disabled 时 admission_ready=true 仅表示该配置不受持久化预算拒绝。",
    "DashboardStats.requests": "只有完成查询才返回数字（可为 0）；读不到时为 null，requests_reason 说明原因。failed 同理。",
    "PresetState.reason_code": "只取 contract.PRESET_STATE_REASONS 登记的值；类型仍为 code，新增原因先登记再产出。",
}

# Nullable values that must name why they are null, and only then: ``field -> reason field``.
UNKNOWN_VALUE_FIELDS: dict[str, dict[str, str]] = {
    "Dashboard": {"pending_restart_count": "pending_restart_reason", "recent_requests": "recent_requests_reason"},
    "DashboardStats": {"requests": "requests_reason", "failed": "failed_reason",
                       "pending_approvals": "pending_approvals_reason"},
}

_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
# Matches the existing settings_admin descriptor IDs, e.g. ``instance.healthBaseUrl``.
_SETTING_ID = re.compile(r"[a-z][a-z0-9_]*(\.[A-Za-z0-9_]+)+\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _parse(lines: list[str]) -> dict[str, tuple[str, bool]]:
    fields = {}
    for line in lines:
        name, kind = (part.strip() for part in line.split(":", 1))
        fields[name] = (kind.rstrip("?"), kind.endswith("?"))
    return fields


DTOS: dict[str, dict[str, tuple[str, bool]]] = {name: _parse(lines) for name, lines in DTOS_SOURCE.items()}


def _enum(name: str):
    return getattr(contract, name)


def _check(kind: str, value: Any, path: str, errors: list[str]) -> None:
    head, _, rest = kind.partition(":")
    if head == "any":
        return
    if head == "secret":
        if value is not None:
            errors.append(f"{path}: secret value must be null")
    elif head == "str":
        if not isinstance(value, str):
            errors.append(f"{path}: expected string")
    elif head == "int":
        if type(value) is not int or value < 0:
            errors.append(f"{path}: expected non-negative integer")
    elif head == "bool":
        if type(value) is not bool:
            errors.append(f"{path}: expected boolean")
    elif head == "ts":
        if not contract.is_utc_timestamp(value):
            errors.append(f"{path}: expected UTC ISO 8601 timestamp ending in Z")
    elif head in ("code", "setting_id", "sha256"):
        pattern = {"code": _CODE, "setting_id": _SETTING_ID, "sha256": _SHA256}[head]
        if not isinstance(value, str) or not pattern.fullmatch(value):
            errors.append(f"{path}: expected {head}")
        elif head == "setting_id" and value not in contract.SETTING_IDS:
            errors.append(f"{path}: {value!r} is not a registered setting id")
    elif head == "id":
        if not isinstance(value, str) or not contract.ID_PATTERNS[rest].fullmatch(value):
            errors.append(f"{path}: expected {rest}")
    elif head == "enum":
        if value not in _enum(rest):
            errors.append(f"{path}: {value!r} is not in {rest}")
    elif head == "ref":
        errors.extend(validate(rest, value, path))
    elif head == "list":
        if not isinstance(value, list):
            errors.append(f"{path}: expected list")
        else:
            for index, item in enumerate(value):
                _check(rest, item, f"{path}[{index}]", errors)
    elif head == "map":
        if not isinstance(value, dict):
            errors.append(f"{path}: expected object")
        else:
            for key, item in value.items():
                _check(rest, item, f"{path}.{key}", errors)
    else:
        raise KeyError(f"unknown schema type {kind}")


def validate(dto: str, value: Any, path: str | None = None) -> list[str]:
    """Return every shape violation; an empty list means the value conforms."""

    path = path or dto
    fields = DTOS[dto]
    if not isinstance(value, dict):
        return [f"{path}: expected {dto} object"]
    errors = [f"{path}: missing {k}" for k in fields if k not in value]
    errors += [f"{path}: unexpected {k}" for k in value if k not in fields]
    for name, (kind, nullable) in fields.items():
        if name not in value:
            continue
        item = value[name]
        if item is None:
            if not nullable and kind not in ("any", "secret"):
                errors.append(f"{path}.{name}: must not be null")
            continue
        _check(kind, item, f"{path}.{name}", errors)
    if not errors:
        errors += check_invariants(dto, value, path)
    return errors


def _same(left: dict | None, right: dict | None) -> bool:
    if left is None or right is None:
        return False
    if left["value"] is not None or right["value"] is not None:
        return left["value"] == right["value"]
    return left["display"] == right["display"]


def check_invariants(dto: str, value: dict[str, Any], path: str) -> list[str]:
    """Cross-field rules that the per-field types cannot express."""

    errors: list[str] = []
    for field, reason in UNKNOWN_VALUE_FIELDS.get(dto, {}).items():
        if (value[field] is None) != (value[reason] is not None):
            errors.append(f"{path}: {reason} is set exactly when {field} is null")
    if dto in ("ServiceFact", "ConnectionFact", "ActiveConfigFact"):
        if value["state"] in contract.UNKNOWN_STATES and value["reason_code"] is None:
            errors.append(f"{path}: unknown state needs reason_code")
    elif dto in ("ConfigCapability", "ActionCapability", "FeatureCapability", "SecretCapability"):
        if dto == "ConfigCapability":
            limited = not (value["catalog"] and value["prepare"] and value["commit"])
            if value["commit"] and not value["prepare"] or value["prepare"] and not value["catalog"]:
                errors.append(f"{path}: commit needs prepare and prepare needs catalog")
        elif dto == "ActionCapability":
            limited = not value["read"] or not all(value["actions"].values())
        elif dto == "FeatureCapability":
            limited = value["status"] in ("unavailable", "planned")
        else:
            limited = not (value["write"] and value["replace"])
            if value["read"]:
                errors.append(f"{path}: secrets are never readable")
        if limited != (value["reason"] is not None):
            errors.append(f"{path}: reason is required exactly when something is unavailable")
    elif dto == "PathDisplay":
        if value["sensitivity"] == "sensitive" and value["path"] is not None:
            errors.append(f"{path}: sensitive path must not be returned")
    elif dto == "SettingDescriptor":
        values = [value[k] for k in ("configured_value", "active_value", "last_known_active_value",
                                     "next_start_value", "reset_target")]
        if value["redacted"] and any(v is not None and v["value"] is not None for v in values):
            errors.append(f"{path}: redacted setting carries a raw value")
        state, active, upcoming = value["value_state"], value["active_value"], value["next_start_value"]
        if (state == "runtime_unknown") != (active is None):
            errors.append(f"{path}: active_value is null exactly when value_state is runtime_unknown")
        if state == "active" and not _same(active, upcoming):
            errors.append(f"{path}: active value_state needs active == next_start")
        if state == "pending_restart" and (not value["restart_required"] or _same(active, upcoming)):
            errors.append(f"{path}: pending_restart needs restart_required and a differing next_start")
        if state == "next_start" and (value["restart_required"] or _same(active, upcoming)):
            errors.append(f"{path}: next_start applies without restart and differs from active")
    elif dto == "RequestSummary":
        relation = contract.REQUEST_ID_RELATIONS[value["kind"]]
        missing = [k for k in relation["required"] if value[k] is None]
        stray = [k for k in relation["null"] if value[k] is not None]
        if missing or stray:
            errors.append(f"{path}: kind {value['kind']} needs {missing} set and {stray} null")
        elif contract.request_id_for(value["kind"], value[relation["primary"]]) != value["request_id"]:
            errors.append(f"{path}: request_id is not derived from {relation['primary']}")
        terminal = value["state"] in contract.TERMINAL_REQUEST_STATES
        if terminal != (value["finished_at"] is not None) and value["state"] != "outcome_unknown":
            errors.append(f"{path}: finished_at is set exactly for terminal states")
        if value["state"] in contract.UNKNOWN_STATES and value["state_reason"] is None:
            errors.append(f"{path}: outcome_unknown needs state_reason")
        reason = value["state_reason"]
        if reason is not None and value["state"] not in contract.STATE_REASONS[reason]:
            errors.append(f"{path}: state_reason {reason} cannot accompany state {value['state']}")
        if value["needs_approval"] != (reason == "waiting_approval"):
            errors.append(f"{path}: needs_approval is true exactly when state_reason is waiting_approval")
    elif dto == "Approval":
        external = value["approval_kind"] == "external_access"
        bound = (value["approval_id"], value["session_id"], value["run_id"])
        if external and (value["grant_request_id"] is None or any(v is not None for v in bound)):
            errors.append(f"{path}: external access binds grant_request_id only")
        if not external and (value["grant_request_id"] is not None or any(v is None for v in bound)):
            errors.append(f"{path}: agent approval binds approval_id, session_id and run_id")
        if (value["state"] == "pending") == (value["resolved_at"] is not None):
            errors.append(f"{path}: resolved_at is set exactly when the approval is resolved")
    elif dto == "ControlEvent":
        if value["type"] == "event_gap":
            if value["gap"] is None or value["topic"] is not None:
                errors.append(f"{path}: event_gap carries gap and no topic")
        elif value["gap"] is not None or contract.EVENT_TYPES[value["type"]] != value["topic"]:
            errors.append(f"{path}: topic must match the event type")
        if (value["stream_seq"] is not None) and value["request_id"] is None:
            errors.append(f"{path}: stream_seq needs request_id")
    elif dto in ("RunEventPage", "StreamPosition"):
        if value["next_seq"] < value["available_from_seq"]:
            errors.append(f"{path}: next_seq is before available_from_seq")
        if dto == "RunEventPage":
            seqs = [e["stream_seq"] for e in value["events"]]
            if seqs != sorted(set(seqs)) or any(s < value["available_from_seq"] for s in seqs):
                errors.append(f"{path}: stream_seq must increase and start at available_from_seq or later")
            if any(e["request_id"] != value["request_id"] for e in value["events"]):
                errors.append(f"{path}: events belong to another request")
    elif dto == "StreamGap":
        if value["to_seq"] < value["from_seq"]:
            errors.append(f"{path}: gap range is inverted")
    elif dto == "StorageHealth":
        if not value["enabled"] and (value["state"] != "disabled" or value["records_used"] is not None):
            errors.append(f"{path}: disabled persistence reports state disabled and no capacity")
        ready, reason = value["admission_ready"], value["admission_reason"]
        source_reason = value["reason_code"]
        if source_reason in ("storage_not_initialized", "storage_unreadable"):
            if ready is not None or reason != source_reason:
                errors.append(f"{path}: unread storage needs null admission and a matching admission_reason")
        if value["state"] in ("unknown", "unavailable") and ready is True:
            errors.append(f"{path}: unavailable storage cannot report ready admission")
        if ready is None and reason not in contract.UNKNOWN_VALUE_REASONS:
            errors.append(f"{path}: unknown admission needs an UNKNOWN_VALUE_REASONS admission_reason")
        if ready is True and reason is not None:
            errors.append(f"{path}: ready admission carries no admission_reason")
        if ready is False and reason not in contract.STORAGE_ADMISSION_REASONS:
            errors.append(f"{path}: refused admission needs a STORAGE_ADMISSION_REASONS admission_reason")
    elif dto == "Dashboard":
        unread = value["runtime"]["active_config"]["state"] == "runtime_unknown"
        if value["pending_restart_reason"] == "active_snapshot_unavailable" and not unread:
            errors.append(f"{path}: active_snapshot_unavailable needs active_config runtime_unknown")
    elif dto == "PresetState":
        if value["value_state"] == "runtime_unknown" and value["active_preset_id"] is not None:
            errors.append(f"{path}: active_preset_id is null while value_state is runtime_unknown")
        if None in (value["active_preset_id"], value["next_start_preset_id"]) and value["reason_code"] is None:
            errors.append(f"{path}: an unknown or unmatched preset needs reason_code")
        if value["reason_code"] is not None and value["reason_code"] not in contract.PRESET_STATE_REASONS:
            errors.append(f"{path}: reason_code is not in PRESET_STATE_REASONS")
    elif dto == "Error":
        category, _, retryable, _ = contract.ERROR_CODES[value["code"]]
        if value["category"] != category or value["retryable"] != retryable:
            errors.append(f"{path}: category/retryable must match the error code registry")
        if set(value["details"]) - contract.ERROR_DETAIL_KEYS:
            errors.append(f"{path}: details keys outside the allowlist")
    elif dto == "Envelope":
        if value["schema_version"] != contract.SCHEMA_VERSION:
            errors.append(f"{path}: schema_version must be {contract.SCHEMA_VERSION}")
        if value["errors"] and value["data"] is not None:
            errors.append(f"{path}: an error response carries no data")
        if not value["errors"] and value["data"] is None:
            errors.append(f"{path}: a success response carries data")
        fixture_flag = any(w["code"] == "FIXTURE_DATA" for w in value["warnings"])
        if (value["data_source"] == "fixture") != fixture_flag:
            errors.append(f"{path}: fixture data must carry the FIXTURE_DATA warning")
    elif dto in ("ChangeSet", "PresetOverride"):
        if value["expands_privilege"] and value["commit"]["commit"]:
            errors.append(f"{path}: privilege-expanding change sets cannot be committed from the web")
    return errors
