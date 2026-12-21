// 工作台: runtime facts first, then what needs attention and recent requests.

import {
  act, actionReason, activeConfigState, closedButton, closedNote, esc, fmtClock, fmtDateTime, fmtDuration, ic, isReady, levelMark,
  pathText, pill, reasonText, requestPill, resourceState, shortId, stateIc, warningList, withData,
} from '../view.mjs';
import { setupNotice } from './common.mjs';
import { setup } from './setup.mjs';

function hero(rt) {
  const service = rt.service.state;
  const reason = (fact) => (fact.reason_code ? `（${reasonText(fact.reason_code)}）` : '');
  if (service === 'running') {
    if (rt.tunnel.state === 'verified') {
      return rt.mcp_roundtrip.state === 'verified'
        ? ['ok', '服务运行中', 'ChatGPT 可以通过 Tunnel 调用工作区里的工具，工具往返已验收。']
        : ['ok', '服务运行中', `Tunnel 已连接，但工具往返还没有验收${reason(rt.mcp_roundtrip)}。`];
    }
    return [rt.tunnel.state === 'failed' ? 'bad' : 'warn', 'Tunnel 未连接', `MCP 服务仍在运行，但 ChatGPT 暂时连不上这台电脑${reason(rt.tunnel)}。`];
  }
  return {
    starting: ['run', '服务正在启动', `启动完成前，ChatGPT 还不能调用工具${reason(rt.service)}。`],
    stopping: ['run', '服务正在停止', '停止完成前不要重复操作。'],
    stopped: ['unk', '服务已停止', '启动后，ChatGPT 才能通过 Tunnel 调用这台电脑上的工具。配置和执行记录都已保留。'],
    failed: ['bad', '服务失败', `服务没有正常运行${reason(rt.service)}。`],
  }[service] || ['unk', '服务状态未知', `控制面无法确认服务是否在运行${reason(rt.service)}。不会把未知当作已停止或运行中。`];
}

function attentionRows(dash) {
  const rows = dash.attention.map((a) => {
    const kind = { info: 'unk', warning: 'warn', error: 'bad' }[a.severity];
    const target = a.request_id ? act('openReq', a.request_id) : a.setting_id ? act('openSetting', a.setting_id) : act('nav', a.target_page);
    return `<li class="todo">${stateIc(kind)}<div class="grow"><div class="t">${esc(a.message)}</div><div class="d mono">${esc(a.code)}</div></div><button class="btn btn-sm" ${target}>查看</button></li>`;
  });
  const list = rows.length ? `<ul class="rows todo-rows">${rows.join('')}</ul>` : '<div class="empty small">没有需要处理的事项。</div>';
  // Pending restarts are a separate fact, not one of the attention items. Null means unread, not none.
  const restart = dash.pending_restart_count === null
    ? `<div class="panel-foot small muted">重启后生效的设置数未知：${esc(reasonText(dash.pending_restart_reason))}</div>`
    : dash.pending_restart_count
      ? `<div class="panel-foot small muted">另有 ${dash.pending_restart_count} 项设置重启后生效 <button class="link-btn" ${act('pendingSettings')}>查看</button></div>` : '';
  return list + restart;
}

function presetPanel(c, dash) {
  const id = dash.presets.active_preset_id;
  const unknown = `<div class="empty small">当前使用的预设未知${dash.presets.reason_code ? `：${esc(reasonText(dash.presets.reason_code))}` : ''}。</div>`;
  if (id === null) return unknown;
  const presets = c.store.ensure('presets');
  if (!isReady(presets)) return resourceState(presets, '权限预设');
  const preset = presets.data.presets.find((p) => p.preset_id === id);
  if (!preset) return unknown;
  const rows = presets.data.capability_catalog.filter((cap) => cap.preset_dependent).map((cap) => {
    const cell = preset.capabilities[cap.capability_id];
    return `<li>${levelMark(cell.level)}<span class="grow">${esc(cap.label)}</span><span class="muted">${esc(cell.level === 'off' ? ['关闭', cell.detail].filter(Boolean).join(' · ') : cell.detail || '')}</span></li>`;
  });
  return `<ul class="rows cap-rows">${rows.join('')}</ul>`;
}

function recentTable(items, reason) {
  if (items === null) return `<div class="empty small">最近请求未知：${esc(reasonText(reason))}。</div>`;
  if (!items.length) return '<div class="empty small">还没有请求记录。</div>';
  return `<div class="table-wrap"><table class="table"><thead><tr><th>时间</th><th>请求</th><th>工具</th><th>来源</th><th>状态</th><th class="num">耗时</th></tr></thead><tbody>
    ${items.map((r) => `<tr class="click" ${act('openReq', r.request_id)}><td class="mono muted">${fmtClock(r.created_at)}</td><td>${esc(r.title)}</td><td class="mono muted">${esc(r.tool)}</td>
      <td>${r.agent_label ? `<span class="agent-tag">${ic('bot', 'ic-sm')}${esc(r.agent_label)}</span>` : `<span class="muted">${esc(r.caller_label || '—')}</span>`}</td>
      <td>${requestPill(r)}</td><td class="num muted">${esc(fmtDuration(r.duration_ms))}</td></tr>`).join('')}</tbody></table></div>`;
}

export function home(c) {
  if (!isReady(c.boot)) return resourceState(c.boot, '实例信息');
  const boot = c.boot.data;
  const runtime = c.store.ensure('runtime');
  const rt = isReady(runtime) ? runtime.data : boot.runtime;
  // A service that is running keeps its workbench when a next-start path
  // breaks; the setup checks are one click away instead of replacing it.
  if (!boot.instance.setup_completed) {
    if (rt.service.state !== 'running') return setup(c);
    if (c.ui.homeSetup) return setup(c, true);
  }
  const dash = c.store.ensure('dashboard');
  const [kind, title, text] = hero(rt);
  const running = rt.service.state === 'running';
  const lifecycle = running ? ['stop', '停止服务', 'stop', ''] : ['start', '启动服务', 'play', 'btn-primary'];
  const reason = actionReason(boot.capabilities.runtime, lifecycle[0]);
  const started = isReady(runtime) && runtime.data.started_at;
  const [acKind, acText] = activeConfigState(rt.active_config);
  const lastKnown = isReady(runtime) && runtime.data.last_known;
  const stats = isReady(dash) ? [
    // Uptime as of the snapshot, not the browser clock.
    [running && started ? fmtDuration(Date.parse(runtime.envelope.generated_at) - Date.parse(started)) : '—', running ? '本次运行时长' : '服务未运行'],
    dash.data.stats.requests === null
      ? ['未知', `${fmtDateTime(dash.data.stats.since)} 以来的请求`, '', reasonText(dash.data.stats.requests_reason)]
      : [String(dash.data.stats.requests), `${fmtDateTime(dash.data.stats.since)} 以来的请求`],
    [String(dash.data.stats.attention), '需要处理', 'warn'],
    dash.data.stats.pending_approvals === null
      ? ['未知', '待审批', '', reasonText(dash.data.stats.pending_approvals_reason)]
      : [String(dash.data.stats.pending_approvals), '待审批', 'warn'],
  ] : null;
  return `
  ${setupNotice(c)}
  <header class="hero">
    <div class="hero-main">
      <div class="hero-eyebrow">${stateIc(kind)}<span>工作台</span></div>
      <h1>${esc(title)}</h1>
      <p>${esc(text)}</p>
      ${lastKnown ? `<p class="small muted">最后一次已知状态：${esc(lastKnown.service_state)} · ${esc(fmtClock(lastKnown.observed_at))}</p>` : ''}
      <div class="row hero-acts">${closedButton(lifecycle[1], lifecycle[2], reason, `btn-lg ${lifecycle[3]}`)}
        <button class="btn btn-lg" ${act('nav', 'connect')}>连接详情</button>${closedNote(reason)}</div>
    </div>
    <dl class="hero-facts">
      <div><dt>工作区</dt><dd class="mono">${esc(pathText(boot.instance.workspace))}</dd></div>
      <div><dt>本次运行开始</dt><dd>${started ? esc(fmtClock(started)) : '<span class="muted">—</span>'}</dd></div>
      <div><dt>运行中的生效配置</dt><dd>${pill(acKind, acText)}${rt.active_config.reason_code ? ` <span class="small muted">${esc(reasonText(rt.active_config.reason_code))}</span>` : ''}</dd></div>
      <div><dt>实例代数</dt><dd class="mono">${esc(shortId(rt.generation))}</dd></div>
    </dl>
  </header>
  ${stats ? `<div class="stats">${stats.map(([v, l, k, note]) => `<div class="stat"><div class="v ${k && +v ? k : ''}">${esc(v)}</div><div class="l">${esc(l)}</div>${note ? `<div class="l muted">${esc(note)}</div>` : ''}</div>`).join('')}</div>` : ''}
  ${isReady(dash) ? `<div class="home-grid">
    <section class="panel"><div class="panel-h"><h3>需要处理</h3><span class="count attn">${dash.data.attention.length}</span></div>${attentionRows(dash.data)}</section>
    <section class="panel"><div class="panel-h"><h3>当前预设能做什么</h3><button class="link-btn" ${act('nav', 'presets')}>查看预设</button></div>${presetPanel(c, dash.data)}</section>
  </div>
  <div class="section-h"><h2>最近请求</h2><div class="right"><button class="btn btn-sm" ${act('nav', 'requests')}>全部请求 ${ic('arrowR', 'ic-sm')}</button></div></div>
  ${recentTable(dash.data.recent_requests, dash.data.recent_requests_reason)}` : withData(dash, '工作台汇总', () => '')}
  ${warningList([c.boot.envelope, runtime.envelope, dash.envelope])}`;
}

export const actions = {
  openSetup: (_, e, el, ui, rerender) => { Object.assign(ui, { page: 'home', homeSetup: true }); rerender(); },
  closeSetup: (_, e, el, ui, rerender) => { ui.homeSetup = false; rerender(); },
  pendingSettings: (_, e, el, ui, rerender) => { Object.assign(ui, { page: 'settings', setPending: true, setQ: '' }); rerender(); },
};
