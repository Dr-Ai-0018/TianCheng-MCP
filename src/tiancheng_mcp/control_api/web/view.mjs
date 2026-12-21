// Rendering helpers and the Chinese wording for every contract enum. Pages
// build HTML strings; every value that came from a DTO goes through esc().

import { ICONS } from './icons.mjs';

export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
export const ic = (name, cls = '') => `<svg class="ic ${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ''}</svg>`;
export const act = (name, arg) => `data-act="${name}"${arg !== undefined ? ` data-arg="${esc(arg)}"` : ''}`;

// StatusPill: colour always comes with words.
export function pill(kind, text, icon) {
  return `<span class="pill pill-${kind === 'run' ? 'info' : kind}">${icon ? ic(icon, 'ic-sm') : '<span class="dot"></span>'}${esc(text)}</span>`;
}
export function stateIc(kind) {
  const map = { ok: 'check', warn: 'bang', bad: 'x', unk: 'minus', run: 'minus', info: 'minus' };
  return `<span class="state-ic s-${kind === 'info' ? 'run' : kind}">${ic(map[kind] || 'minus')}</span>`;
}

/* ---------------- facts ---------------- */

export const SERVICE = {
  starting: ['run', '启动中'], running: ['ok', '运行中'], stopping: ['run', '停止中'],
  stopped: ['unk', '已停止'], failed: ['bad', '失败'], unknown: ['unk', '状态未知'],
};
const CONNECTION = { unverified: ['warn', '未验证'], verified: ['ok', '已验证'], partial: ['warn', '部分可用'], failed: ['bad', '失败'], unknown: ['unk', '未知'] };
const TUNNEL = { ...CONNECTION, verified: ['ok', '已连接'], failed: ['bad', '未连接'] };
const ROUNDTRIP = { ...CONNECTION, verified: ['ok', '已验收'], unverified: ['warn', '未验收'] };
const ACTIVE_CONFIG = { readable: ['ok', '可读取'], runtime_unknown: ['unk', '未知'] };

export const serviceState = (fact) => SERVICE[fact.state] || ['unk', fact.state];
export const connectionState = (fact) => CONNECTION[fact.state] || ['unk', fact.state];
export const tunnelState = (fact) => TUNNEL[fact.state] || ['unk', fact.state];
export const roundtripState = (fact) => ROUNDTRIP[fact.state] || ['unk', fact.state];
export const activeConfigState = (fact) => ACTIVE_CONFIG[fact.state] || ['unk', fact.state];

/* ---------------- requests ---------------- */

const REQUEST = {
  accepted: ['info', '已受理'], running: ['info', '进行中'], cancel_requested: ['info', '正在取消'],
  completed: ['ok', '成功'], failed: ['bad', '失败'], cancelled: ['unk', '已取消'], timeout: ['bad', '超时'],
  interrupted: ['warn', '已中断'], expired: ['unk', '已过期'], outcome_unknown: ['unk', '结果未知'],
};
export function requestState(summary) {
  if (summary.needs_approval) return ['warn', '待审批'];
  if (summary.state === 'failed' && summary.state_reason === 'access_denied') return ['bad', '已拒绝执行'];
  return REQUEST[summary.state] || ['unk', summary.state];
}
export const requestPill = (summary) => pill(...requestState(summary));
export const STATE_REASONS = {
  waiting_approval: '等待在本机审批', access_denied: '当前权限策略拒绝执行', exit_code_nonzero: '命令已执行，但返回了非零退出码',
  execution_error: '执行过程中出错', server_restart: '服务重启时这个请求还没有结束', launch_outcome_unconfirmed: '无法确认是否已经启动',
  outcome_not_recorded: '没有记录最终结果', unrecognized_backend_state: '后端返回了无法识别的状态',
};
export const RESULT = {
  available: ['ok', '可取回'], pending: ['info', '尚未产生'], expired: ['unk', '已过保留期'],
  unavailable: ['unk', '不可用'], not_captured: ['unk', '当时的记录模式没有保存'],
};
export const PHASES = { received: '收到请求', permission_checked: '权限检查', waiting_approval: '等待审批', running: '执行中', result: '返回结果' };
export const APPROVAL = { pending: ['warn', '待处理'], approved: ['ok', '已批准'], denied: ['unk', '已拒绝'], expired: ['unk', '已过期'], withdrawn: ['unk', '已撤回'] };
export const APPROVAL_KINDS = {
  agent_command: 'Agent 运行命令', agent_file_change: 'Agent 修改文件', agent_network: 'Agent 访问网络',
  agent_permission: 'Agent 权限', external_access: '外部目录访问',
};
export const KINDS = { agent_run: 'Agent 运行', job: '后台任务', process: '进程', tool_call: '工具调用', access_request: '访问申请' };
export const ORIGINS = { mcp: 'MCP 调用方', local_admin: '本机管理端', supervisor: 'Supervisor', unknown: '未知来源' };

/* ---------------- capabilities, settings, presets ---------------- */

// Capability matrix levels -> prototype visual classes and comparison rank.
export const LEVELS = {
  allowed: { cls: 'allow', mark: ['check', 'ok'], label: '允许', rank: 2 },
  limited: { cls: 'limited', mark: ['half', 'accent'], label: '受控', rank: 1 },
  per_grant: { cls: 'grant', mark: ['bang', 'warn'], label: '逐次授权', rank: 1.5 },
  off: { cls: 'off', mark: ['minus', 'faint'], label: '关闭', rank: 0 },
  high_risk: { cls: 'danger', mark: ['bang', 'bad'], label: '高风险', rank: 3 },
  not_enforceable: { cls: 'warn', mark: ['bang', 'warn'], label: '无法限制', rank: 2 },
  independent: { cls: 'indep', mark: ['minus', 'faint'], label: '独立设置', rank: -1 },
};
export const levelMark = (level) => { const [icon, tone] = (LEVELS[level] || LEVELS.off).mark; return `<span class="lv-mark ${tone}">${ic(icon)}</span>`; };
export function levelTag(cell) {
  const level = LEVELS[cell.level] || LEVELS.off;
  // 'off' keeps its explanation: an off cell may still be reachable another way.
  const text = [cell.level === 'allowed' ? '' : level.label, cell.detail].filter(Boolean).join(' · ') || level.label;
  return `<span class="lv lv-${level.cls}">${levelMark(cell.level)}<span class="lv-t">${esc(text)}</span></span>`;
}
export const DOMAINS = {
  files: '文件', git: 'Git', commands: '命令', agent: 'Agent', external_paths: '外部路径',
  execution_environment: '执行环境', file_exchange: '文件交换',
};
export const RISK = { low: ['low', '低'], medium: ['mid', '中'], high: ['high', '高'] };
export const riskTag = (risk) => { const [cls, text] = RISK[risk] || ['mid', risk]; return `<span class="tag risk-${cls}">风险${esc(text)}</span>`; };
export const VALUE_STATES = {
  active: '与下次启动值相同', next_start: '下次生效，无需重启', pending_restart: '重启后生效', runtime_unknown: '读不到运行中的值',
};
export const APPLY_MODES = {
  immediate: '立即', new_session: '新 session', next_cleanup: '下次清理', next_start: '下次启动', per_grant: '按授权', not_applicable: '不适用',
};
export const SCOPES = { service_instance: '服务实例', host: '本机', agent_profile: 'Agent Profile', connection_profile: '连接 Profile', install: '安装' };
export const SOURCES = {
  local_config: '本机配置', defaults: '默认配置', builtin: '程序内置默认', secret_store: '本机密钥存储', policy_file: '策略文件',
  environment: '环境变量', runtime: '运行实例', install: '安装',
};
export const CHECKS = {
  ready: ['ok', '就绪'], warning: ['warn', '需要注意'], missing: ['bad', '缺失'], failed: ['bad', '失败'],
  unknown: ['unk', '未知'], not_checked: ['unk', '未检查'],
};
export const ASSESSMENTS = {
  ok: ['ok', '可用'], archive: ['warn', '是压缩包，需要先解压'], inside_service_source: ['warn', '位于服务源码目录内'],
  too_broad: ['bad', '范围过大'], missing: ['bad', '不存在'],
};
export const SECRET_KINDS = { tunnel_runtime_secret: 'Tunnel 运行密钥', control_plane_api_key: '控制面 API Key', provider_credential_ref: 'Provider 凭据引用' };

/* ---------------- reasons ---------------- */

// reason_code / capability reason / next_action wording. Unknown codes are
// shown verbatim so nothing is hidden behind a guess.
export const REASONS = {
  // capability reasons
  read_only_phase: '当前是只读阶段，暂不开放修改', service_not_running: '服务未运行', persistence_disabled: '未开启任务持久化',
  platform_unsupported: '此平台不支持', not_implemented: '控制面尚未提供', planned: '计划中', policy_forbids: '策略不允许',
  privilege_expansion_blocked: '扩大权限的变更不能通过网页提交', provider_not_installed: '未安装', not_configured: '未配置',
  not_wired: '页面尚未接入这个操作',
  // runtime observation
  service_starting: '服务正在启动', service_stopping: '服务正在停止', supervisor_disabled: '未启用 supervisor，无法从状态文件判断',
  runtime_observer_unavailable: '这个平台还没有运行状态观察器', supervisor_state_unreadable: '状态文件无法读取',
  supervisor_state_stale: '状态文件已过期（进程号可能已被复用）', supervisor_exited_unexpectedly: 'supervisor 意外退出',
  process_check_unavailable: '无法检查 supervisor 进程', supervisor_recovering: '正在自动恢复',
  restart_budget_exhausted: '自动恢复次数已用尽', supervisor_failed: 'supervisor 失败', unrecognized_supervisor_state: '无法识别的 supervisor 状态',
  tunnel_not_ready: 'Tunnel 尚未就绪', roundtrip_probe_unavailable: '无法自动探测，需要在 ChatGPT 中实际调用一次',
  active_snapshot_unavailable: '控制面读不到运行中的生效配置', stop_timeout: '停止超时', stop_deadline_exceeded: '超过停止时限',
  tunnel_client_exited: 'tunnel-client 已退出', tunnel_failed: 'Tunnel 连接失败', tunnel_unavailable: 'Tunnel 不可用',
  provider_not_tested: 'Provider 尚未检测', setup_incomplete: '首次配置尚未完成', not_found: '未找到',
  local_service_not_probed: 'supervisor 在运行，控制面无法单独确认 MCP 服务',
  client_path_only: '只检查了配置的路径，没有运行它，也不能确认当前运行的是这一个',
  next_start_client_unavailable: '配置的路径不可用，下次启动会失败；这不能说明当前客户端是否运行',
  agent_not_checked: '尚未检查 Agent 配置或运行状态',
  runtime_capacity_reached: '运行容量已满', state_dir_mode: '状态目录权限不符合要求',
  // environment checks
  probe_timeout: '版本探测超时', probe_failed: '无法运行版本探测', version_unrecognized: '无法识别版本号',
  version_too_old: '版本过低', not_executable: '没有执行权限', not_writable: '目录不可写',
  inside_workspace: '位于工作区内', mode_not_0700: '权限不是 0700',
  // values the control plane cannot observe
  approvals_not_observable: '待审批的外部授权只在服务内存中，控制面读不到', request_history_not_connected: '控制面尚未接入请求记录',
  storage_not_initialized: '历史库尚未创建', storage_unreadable: '历史库无法读取',
  tool_calls_not_recorded: '执行记录已关闭，同步工具调用没有记录，无法数全',
  request_index_behind: '请求索引还在追赶执行记录，稍后再看',
  execution_records_unreadable: '执行记录或请求索引无法读取',
  execution_records_incomplete: '今天的执行记录有丢失或已被淘汰，数字可能不全',
  request_history_changed: '请求历史已变化，请重新载入列表',
  // preset state
  profile_not_inspectable: '控制面不读取 Tunnel profile，请在 tc 中查看', preset_unmatched: '后端开关与任何预设都不完全一致',
  runtime_switches_not_located: '控制面尚未定位运行能力声明，请在本机启动入口查看预设',
  grants_without_exec: '工作区命令执行未开启，外部授权仍可能批准执行',
  // storage admission
  record_capacity: '历史库记录数已满', database_capacity: '历史库容量已满', closed: '历史库已关闭',
  // next actions
  restart_service: '重启服务', run_agent_preflight: '运行 Agent 预检',
  // sync
  generation_changed: '服务已重启', revision_changed: '配置或运行状态已变化', event_gap: '实时事件有缺失',
  config_changed: '配置已变化', events_reconnected: '实时连接已恢复', connection_restored: '与控制面的连接已恢复',
  page_resumed: '页面回到前台', event_unreadable: '收到无法解析的事件', event_unrecognized: '收到未登记的事件',
  events_disconnected: '实时连接中断', poll_failed: '读取运行状态失败',
  // event gaps
  retention_evicted: '超出保留范围，已被清理', control_plane_restarted: '控制面已重启', client_too_slow: '页面接收过慢',
  capture_disabled: '当时的记录模式没有保存', unknown: '原因未知',
};
export const reasonText = (code) => (code == null ? '' : REASONS[code] || code);

/* ---------------- time and size ---------------- */

const pad = (n) => String(n).padStart(2, '0');
export function fmtClock(ts) {
  if (!ts) return '—';
  const d = new Date(ts);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
export function fmtDateTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
export function fmtDuration(ms) {
  if (ms == null) return '—';
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  const minutes = Math.floor(ms / 60000);
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}
export function fmtBytes(n) {
  if (n == null) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB'];
  let value = n;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${unit ? value.toFixed(1) : value} ${units[unit]}`;
}
export const shortId = (id) => (id ? `${id.slice(0, id.indexOf('_') + 9)}…` : '—');

// A path is shown only when the contract returned it (never for sensitive).
export function pathText(display) {
  if (!display) return '—';
  return display.path ?? display.label;
}

/* ---------------- resource states ---------------- */

// Loading, unavailable, failed and blocked each get their own look; data is
// rendered only from a ready (or refreshing) resource.
export function resourceState(res, what) {
  if (res.status === 'loading' || res.status === 'idle') return `<div class="res-state">${ic('refresh', 'spin ic-sm')}<span>正在读取${esc(what)}…</span></div>`;
  if (res.status === 'blocked') return `<div class="res-state">${ic('lock', 'ic-sm')}<span>等待与控制面建立会话。</span></div>`;
  if (res.status === 'unavailable') {
    return `<div class="callout res-unavailable">${ic('lock')}<div><b>${esc(what)}暂不可用</b>：${esc(reasonText(res.reason))}<span class="code-ref mono">${esc(res.reason)}</span></div></div>`;
  }
  const error = res.error;
  const text = error.code === 'UNKNOWN_ROUTE' ? `控制面当前版本还没有提供${what}。` : error.message;
  return `<div class="callout callout-bad res-error">${ic('alert')}<div><b>${esc(what)}读取失败</b>：${esc(text)}<span class="code-ref mono">${esc(error.code)}</span>${
    error.retryable ? '<span class="small muted">稍后会随下一次同步重试。</span>' : ''}</div></div>`;
}
export const isReady = (res) => res.status === 'ready' || res.status === 'refreshing';
export const withData = (res, what, render) => (isReady(res) ? render(res.data, res.envelope) : resourceState(res, what));

// Every write in this phase is closed; the button says why instead of acting.
export function actionReason(capability, name) {
  if (!capability) return 'not_implemented';
  const allowed = name in (capability.actions || {}) ? capability.actions[name] : capability[name];
  return allowed ? 'not_wired' : (capability.reason || 'not_implemented');
}
export function closedButton(label, icon, reason, cls = '') {
  return `<button class="btn ${cls}" disabled title="${esc(reasonText(reason))}">${icon ? ic(icon, 'ic-sm') : ''}${esc(label)}</button>`;
}
export const closedNote = (reason) => `<span class="small muted closed-note">${ic('lock', 'ic-sm')}${esc(reasonText(reason))}</span>`;

export function warningList(envelopes) {
  const seen = new Map();
  envelopes.filter(Boolean).forEach((env) => env.warnings.forEach((w) => seen.set(w.code, w)));
  if (!seen.size) return '';
  return `<ul class="warn-list">${[...seen.values()].map((w) => `<li>${ic('info', 'ic-sm')}<span>${esc(w.message)}</span><span class="code-ref mono">${esc(w.code)}</span></li>`).join('')}</ul>`;
}
