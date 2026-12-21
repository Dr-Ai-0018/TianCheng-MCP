// 请求与日志: request list, one request's timeline, parameters, ID relations,
// approvals and its redacted event summaries. Unknown outcomes are never
// replayed; every action here is closed in this phase.

import {
  APPROVAL, APPROVAL_KINDS, KINDS, ORIGINS, PHASES, RESULT, STATE_REASONS, act, actionReason, closedButton, closedNote,
  esc, fmtBytes, fmtClock, fmtDateTime, fmtDuration, ic, isReady, pill, reasonText, requestPill, requestState,
  resourceState, warningList, withData,
} from '../view.mjs';
import { bootGate, pageHead, setupNotice } from './common.mjs';
import { launchesView } from './launches.mjs';

const TITLE = '请求与日志';
const INTRO = 'ChatGPT 的每一次工具调用和本地 Agent 运行。参数和事件都是脱敏摘要；结果只按需读取。';
const FILTERS = [['all', '全部'], ['active', '进行中'], ['approval', '待审批'], ['failed', '失败'], ['unknown', '未知']];
const MATCH = {
  all: () => true,
  active: (r) => ['accepted', 'running', 'cancel_requested'].includes(r.state) && !r.needs_approval,
  approval: (r) => r.needs_approval,
  failed: (r) => ['failed', 'timeout'].includes(r.state),
  unknown: (r) => ['outcome_unknown', 'interrupted'].includes(r.state),
};
const ACTION_LABELS = { read_result: ['读取结果', 'download'], cancel: ['取消运行', 'stop'], respond_approval: ['处理审批', 'check'], start_new_request: ['发起新请求', 'refresh'] };
const ID_FIELDS = [['request_id', '请求 ID'], ['session_id', 'Session'], ['run_id', 'Run'], ['job_id', 'Job'], ['process_id', '进程'],
  ['invocation_id', '调用'], ['grant_request_id', '授权申请'], ['generation', '实例代数']];

// The first page plus every page "加载更多" asked for, in order. A request
// already listed keeps its first place: the first page refreshes with live
// updates while later pages stay as they were read.
function loaded(c, first) {
  const cursors = c.ui.reqMore || [];
  const seen = new Set(first.items.map((r) => r.request_id));
  const items = [...first.items];
  let next = first.next_cursor;
  let pending = null;
  for (const cursor of cursors) {
    const res = c.store.ensure('requestsMore', cursor);
    if (!isReady(res)) { pending = res; break; }
    for (const r of res.data.items) if (!seen.has(r.request_id)) { seen.add(r.request_id); items.push(r); }
    next = res.data.next_cursor;
  }
  return { items, next, pending, stale: cursors.length > 0 && cursors[0] !== first.next_cursor };
}

function moreFooter(more) {
  const reload = `<button class="btn btn-sm" ${act('reqReload')}>${ic('refresh', 'ic-sm')}重新载入</button>`;
  const { pending } = more;
  if (pending && (pending.status === 'loading' || pending.status === 'idle')) {
    return `<div class="req-more">${ic('refresh', 'spin ic-sm')}<span class="small muted">正在加载更多…</span></div>`;
  }
  if (pending) {
    const changed = pending.status === 'error' && pending.error.code === 'INVALID_CURSOR';
    const text = changed ? '列表在翻页期间有变化，无法接着往下加载。' : pending.status === 'error' ? `加载更多失败：${pending.error.message}` : `加载更多暂不可用：${reasonText(pending.reason)}`;
    return `<div class="req-more">${ic('alert', 'ic-sm')}<span class="small">${esc(text)}</span>${reload}</div>`;
  }
  const stale = more.stale ? `<div class="req-more"><span class="small muted">列表开头已刷新，后面已载入的行停留在载入时的状态。</span>${reload}</div>` : '';
  const button = more.next ? `<div class="req-more"><button class="btn btn-sm" ${act('reqMore', more.next)}>加载更多</button></div>` : '';
  return stale + button;
}

function capabilityFor(c, name) {
  return name === 'respond_approval' ? actionReason(c.caps.approvals, 'respond') : actionReason(c.caps.requests, name);
}

function timeline(steps) {
  return steps.map((step, i) => {
    const cls = { done: 'done', failed: 'fail', current: step.phase === 'waiting_approval' ? 'wait' : 'cur', skipped: 'skip' }[step.state] || '';
    const mark = { done: ic('check'), fail: ic('x'), wait: ic('clock'), cur: ic('refresh', 'spin') }[cls] || i + 1;
    return `<div class="tl ${cls}"><div class="b">${mark}</div><div class="n">${esc(PHASES[step.phase] || step.phase)}</div>
      <div class="s">${esc(step.at ? fmtClock(step.at) : '—')}</div><div class="s">${esc(step.note || '')}</div></div>`;
  }).join('');
}

function stateCard(c, d) {
  const s = d.summary;
  const why = s.state_reason ? STATE_REASONS[s.state_reason] || s.state_reason : '';
  if (s.state === 'outcome_unknown' || s.state === 'interrupted') {
    return `<div class="c-card warn"><h4>${ic('help', 'ic-sm')}${s.state === 'interrupted' ? '运行已中断' : '运行结果未知'}</h4>
      <p>${esc(why)}。天澄<b>不会自动重放</b>这个请求，以免重复产生副作用；只能查看记录，或由你决定是否发起新请求。</p></div>`;
  }
  if (s.needs_approval) {
    const pending = d.approvals.filter((a) => a.state === 'pending');
    return `<div class="c-card warn"><h4>${ic('folder', 'ic-sm')}等待在本机审批</h4>
      ${pending.map((a) => `<p>${esc(a.summary)}</p><dl class="kv"><dt>类型</dt><dd>${esc(APPROVAL_KINDS[a.approval_kind] || a.approval_kind)}</dd>
        <dt>创建</dt><dd>${esc(fmtDateTime(a.created_at))}</dd><dt>过期</dt><dd>${esc(a.expires_at ? fmtDateTime(a.expires_at) : '随会话结束')}</dd></dl>`).join('')
        || '<p>审批记录还没有同步到这里。</p>'}
      <p class="small muted">只能在本机批准，ChatGPT 无法替你批准。</p></div>`;
  }
  if (['accepted', 'running', 'cancel_requested'].includes(s.state)) {
    return `<div class="c-card"><h4>${ic('activity', 'ic-sm')}${s.state === 'cancel_requested' ? '正在取消' : '进行中'}</h4>
      <p>开始于 ${esc(fmtClock(s.created_at))}，最近更新 ${esc(fmtClock(s.updated_at))}。状态变化随同步自动刷新；取消不会回滚已经写入的文件。</p></div>`;
  }
  const [kind, text] = requestState(s);
  const [rk, rtext] = RESULT[d.result.availability] || ['unk', d.result.availability];
  const tone = { bad: 'bad', ok: '', warn: 'warn' }[kind] ?? '';
  return `<div class="c-card ${tone}"><h4>${ic(kind === 'ok' ? 'check' : kind === 'bad' ? 'x' : 'minus', 'ic-sm')}${esc(text)}</h4>
    ${why ? `<p>${esc(why)}。</p>` : ''}
    <dl class="kv"><dt>结果</dt><dd>${pill(rk, rtext)}${d.result.size_bytes != null ? ` <span class="small muted">${esc(fmtBytes(d.result.size_bytes))}</span>` : ''}</dd>
      ${d.result.expires_at ? `<dt>保留到</dt><dd>${esc(fmtDateTime(d.result.expires_at))}</dd>` : ''}
      ${d.result.reason_code ? `<dt>说明</dt><dd>${esc(reasonText(d.result.reason_code))}</dd>` : ''}</dl></div>`;
}

function actionsCard(c, d) {
  const names = d.actions.filter((name) => name !== 'inspect');
  if (!names.length) return '';
  const first = capabilityFor(c, names[0]);
  return `<div class="c-card"><div class="acts acts-flush">${names.map((name) => closedButton(...(ACTION_LABELS[name] || [name, null]), capabilityFor(c, name), 'btn-sm')).join('')}
    ${closedNote(first)}</div>${names.includes('start_new_request') ? '<p class="small muted">发起新请求会创建新的 run，原记录保持不变。</p>' : ''}</div>`;
}

function inspector(c, d, partial = false) {
  const s = d.summary;
  if (c.ui.reqTab === 'ids') {
    return `<div><h5>ID 关系</h5><dl class="kv"><dt>类型</dt><dd>${esc(KINDS[s.kind] || s.kind)}</dd><dt>来源</dt><dd>${esc(ORIGINS[s.origin] || s.origin)}</dd>
      ${ID_FIELDS.filter(([key]) => s[key]).map(([key, label]) => `<dt>${label}</dt><dd class="mono small">${esc(s[key])}</dd>`).join('')}</dl></div>
      <p class="muted small">request_id 由主 ID 派生；同一 run 的审批不能跨 run 复用。</p>`;
  }
  if (c.ui.reqTab === 'approvals') {
    if (!d.approvals.length) return `<div class="muted small">${partial ? '控制面尚未接入这个请求的审批记录。' : '这个请求没有审批记录。'}</div>`;
    return d.approvals.map((a) => `<div class="c-card approval-card"><div class="row">${pill(...(APPROVAL[a.state] || ['unk', a.state]))}<span class="small">${esc(APPROVAL_KINDS[a.approval_kind] || a.approval_kind)}</span></div>
      <p>${esc(a.summary)}</p><p class="small muted">创建 ${esc(fmtDateTime(a.created_at))}${a.resolved_at ? ` · 处理于 ${esc(fmtDateTime(a.resolved_at))}` : ''}</p></div>`).join('');
  }
  return `<div><h5>请求信息</h5><dl class="kv"><dt>工具</dt><dd class="mono">${esc(s.tool)}</dd>
    ${d.parameters.map((p) => `<dt>${esc(p.label)}</dt><dd>${p.redacted ? `<span class="redact">已脱敏</span> ${esc(p.value)}` : esc(p.value)}</dd>`).join('')}
    <dt>耗时</dt><dd>${esc(fmtDuration(s.duration_ms))}</dd></dl></div>
    <p class="muted small">脱敏级别：${esc({ none: '未脱敏', partial: '部分脱敏', full: '完全脱敏' }[d.redaction])}。完整命令和环境不会出现在这里。</p>`;
}

function eventsPane(c, d, partial = false) {
  if (d.events.next_seq <= d.events.available_from_seq && !d.events.has_more) return `<div class="muted small log-empty">${partial ? '控制面尚未接入这个请求的事件，仅显示概要。' : '这个请求没有可显示的事件。'}</div>`;
  const res = c.store.ensure('runEvents', d.summary.request_id);
  return withData(res, '事件', (page) => {
    const gap = page.cursor_gap ? `<div class="log-line gap">${ic('alert', 'ic-sm')}<span>第 ${page.cursor_gap.from_seq}–${page.cursor_gap.to_seq} 条事件已不可用：${esc(reasonText(page.cursor_gap.reason))}。缺口只以服务端报告为准。</span></div>` : '';
    return gap + page.events.map((ev) => `<div class="log-line"><span class="t">${esc(fmtClock(ev.occurred_at))}</span><span class="lvl ${ev.level === 'error' ? 'ERROR' : ev.level === 'warning' ? 'WARN' : 'INFO'}">${esc(ev.level)}</span>
      <span class="src">[${esc(ev.type)} #${ev.stream_seq}]</span><span>${esc(ev.text || '')}${ev.truncated ? ' <span class="muted">（已截断）</span>' : ''}</span></div>`).join('');
  });
}

function center(c, id) {
  const res = c.store.ensure('request', id);
  if (!isReady(res)) return { head: '', body: resourceState(res, '请求详情'), insp: '', log: '' };
  const d = res.data;
  const s = d.summary;
  const partial = res.envelope.warnings.some((w) => w.code === 'REQUEST_HISTORY_PARTIAL');
  const icon = s.kind === 'agent_run' ? 'bot' : s.tool.startsWith('git') ? 'git' : s.kind === 'access_request' ? 'folder' : 'terminal';
  return {
    head: `<div class="c-req-h"><div class="req-ic">${ic(icon)}</div><div class="grow"><h2>${esc(s.title)}</h2><div class="id">${esc(s.tool)} · ${esc(s.request_id)}</div></div>
      ${requestPill(s)}<span class="dur mono">${esc(fmtDuration(s.duration_ms))}</span></div><div class="timeline">${timeline(d.timeline)}</div>`,
    body: stateCard(c, d) + actionsCard(c, d),
    insp: `<div class="tabs"><div class="seg seg-sm">${[['params', '参数'], ['ids', '关联 ID'], ['approvals', '审批']].map(([tab, t]) =>
      `<button class="${c.ui.reqTab === tab ? 'on' : ''}" ${act('reqTab', tab)}>${t}</button>`).join('')}</div></div><div class="insp">${inspector(c, d, partial)}</div>`,
    log: eventsPane(c, d, partial),
    envelope: res.envelope,
  };
}

export function requests(c) {
  const gated = bootGate(c, TITLE, INTRO);
  if (gated) return gated;
  const byLaunch = c.ui.reqView === 'launches';
  const head = pageHead(TITLE, INTRO) + setupNotice(c) + `<div class="seg seg-sm view-switch">${[['list', '按请求'], ['launches', '按启动']].map(([v, t]) =>
    `<button class="${(byLaunch ? 'launches' : 'list') === v ? 'on' : ''}" ${act('reqView', v)}>${t}</button>`).join('')}</div>`;
  if (byLaunch) return launchesView(c, head);
  const res = c.store.ensure('requests');
  if (!isReady(res)) return head + resourceState(res, '请求列表');
  const more = loaded(c, res.data);
  const items = more.items;
  if (!items.length) {
    const partial = res.envelope.warnings.some((w) => w.code === 'REQUEST_HISTORY_PARTIAL');
    return `${head}<div class="console"><div class="c-empty">${ic('list')}<h3>${partial ? '当前批次没有可显示的历史请求' : '还没有请求记录'}</h3><p>${partial ? '工具调用、后台任务、Agent 运行和本机进程会显示在这里；下方提示说明了哪些来源暂时读不到。' : 'ChatGPT 的工具调用和 Agent 运行会显示在这里。'}</p></div></div>${warningList([res.envelope])}`;
  }
  const list = items.filter(MATCH[c.ui.reqFilter] || MATCH.all);
  // A call opened from a launch may lie beyond the loaded pages; it stays open until another is picked.
  const id = items.some((r) => r.request_id === c.ui.req) || (c.ui.req && c.ui.req === c.ui.reqPinned) ? c.ui.req : items[0].request_id;
  const view = center(c, id);
  return `${head}<div class="console">
    <section class="pane">
      <div class="pane-h">请求列表 <span class="muted">(${items.length}${res.data.total_estimate != null ? ` / 约 ${res.data.total_estimate}` : ''})</span></div>
      <div class="c-filter"><div class="seg seg-sm">${FILTERS.map(([f, t]) => `<button class="${c.ui.reqFilter === f ? 'on' : ''}" ${act('reqFilter', f)}>${t}</button>`).join('')}</div>
        ${more.next || more.items.length > res.data.items.length ? `<div class="small muted">筛选只作用于已载入的 ${items.length} 行。</div>` : ''}</div>
      <div class="req-list">${list.map((r) => `<button class="req ${r.request_id === id ? 'on' : ''}" ${act('openReq', r.request_id)}>
        <span class="time">${esc(fmtClock(r.created_at))}</span><span><div class="title">${esc(r.title)}</div><div class="tool">${esc(r.tool)}</div></span>
        <span class="end">${requestPill(r)}<span>${esc(r.duration_ms != null ? fmtDuration(r.duration_ms) : '—')}</span></span>
        <span class="who"><span class="agent-tag">${r.agent_label ? ic('bot', 'ic-sm') + esc(r.agent_label) : esc(r.caller_label || '—')}</span></span></button>`).join('')
        || '<div class="muted small empty-filter">没有符合条件的请求</div>'}${moreFooter(more)}</div>
    </section>
    <section class="pane c-center">${view.head}${view.body}</section>
    <section class="pane c-insp">${view.insp}</section>
    <section class="pane c-log"><div class="pane-h">事件摘要 <span class="muted small">已脱敏</span></div><div class="lines">${view.log}</div></section>
  </div>${warningList([res.envelope, view.envelope])}`;
}

export const actions = {
  reqFilter: (f, e, el, ui, rerender) => { ui.reqFilter = f; rerender(); },
  reqTab: (t, e, el, ui, rerender) => { ui.reqTab = t; rerender(); },
  reqMore: (cursor, e, el, ui, rerender) => { ui.reqMore = [...(ui.reqMore || []), cursor]; rerender(); },
};
