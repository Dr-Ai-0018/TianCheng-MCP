// 请求与日志 · 按启动查看: every tc start, how it ended, its reconnects and
// the tool calls it received. Read only; the list is newest first.

import { act, esc, fmtBytes, fmtDateTime, fmtDuration, ic, isReady, pill, requestPill, resourceState, warningList } from '../view.mjs';

const END = {
  stopped: ['ok', '正常停止'], window_closed: ['ok', '关闭窗口'], failed: ['bad', '异常退出'],
  abandoned: ['warn', '没来得及收尾'], unknown: ['unk', '结束方式未知'],
};
const KIND = { supervisor: 'tc 启动', mcp: '单独运行的 MCP 服务', local_admin: '本机命令', unknown: '未知来源' };
const STORAGE_WARNINGS = {
  storage_over_threshold: '记录总量超过了提醒阈值，可以在 tc 启动时选择开启自动清理。',
  crash_storm: '最近一小时 tc 启动次数异常多，可能在反复崩溃重启。',
  unsafe_record_folders: '有记录文件夹的权限或链接不安全，已跳过。',
};

export function launchState(item) {
  if (item.state === 'running') return ['ok', '运行中'];
  if (item.state === 'unknown') return ['unk', '状态未知'];
  return END[item.end_reason] || END.unknown;
}

function span(item) {
  if (!item.started_at) return '—';
  const end = item.ended_at ? Date.parse(item.ended_at) : Date.now();
  return fmtDuration(Math.max(0, end - Date.parse(item.started_at)));
}

function storageBar(storage) {
  if (!storage) return '<div class="launch-storage small muted">记录占用：tc 启动约 1 分钟后完成第一次统计。</div>';
  const warn = storage.warnings.map((code) => `<div class="callout callout-warn">${ic('alert')}<div>${esc(STORAGE_WARNINGS[code] || code)}</div></div>`).join('');
  return `${warn}<div class="launch-storage small muted">记录共占用 <b>${esc(fmtBytes(storage.total_bytes))}</b>
    （提醒阈值 ${esc(fmtBytes(storage.warn_total_bytes))}）· ${storage.runs} 次启动 · 最早 ${esc(fmtDateTime(storage.oldest_run_at))}
    · 自动清理${storage.auto_cleanup ? '已开启' : '未开启'} · 统计于 ${esc(fmtDateTime(storage.measured_at))}</div>`;
}

function row(item, selected) {
  const [kind, text] = launchState(item);
  return `<button class="req ${selected ? 'on' : ''}" ${act('openLaunch', item.launch_id)}>
    <span class="time">${esc(fmtDateTime(item.started_at))}</span>
    <span><div class="title">${esc(KIND[item.kind] || item.kind)}</div>
      <div class="tool">${item.reconnects ? `重连 ${item.reconnects} 次 · ` : ''}${item.requests} 次调用${item.failed ? ` · ${item.failed} 次失败` : ''}</div></span>
    <span class="end">${pill(kind, text)}<span>${esc(span(item))}</span></span>
    <span class="who">${item.incomplete ? `<span class="small muted">${ic('alert', 'ic-sm')}记录不完整</span>` : ''}</span></button>`;
}

function attempts(list) {
  let connection = 0;
  return list.map((a) => {
    const name = a.origin === 'mcp' ? `MCP 连接 #${connection += 1}` : a.origin === 'supervisor' ? 'tc 守护进程' : (KIND[a.origin] || a.origin);
    const [kind, text] = a.state === 'running' ? ['ok', '运行中'] : a.state === 'ended' ? (a.shutdown_incomplete ? ['warn', '没来得及收尾'] : ['ok', '已结束']) : ['unk', '状态未知'];
    return `<div class="launch-attempt"><span class="grow">${esc(name)}</span>
      <span class="small muted mono">${esc(fmtDateTime(a.started_at))} → ${esc(a.ended_at ? fmtDateTime(a.ended_at) : '…')}</span>${pill(kind, text)}</div>`;
  }).join('');
}

function detail(c, id) {
  const res = c.store.ensure('launch', id);
  if (!isReady(res)) return { body: resourceState(res, '启动详情'), envelope: null };
  const { launch: item, attempts: list, requests, requests_truncated: truncated } = res.data;
  const [kind, text] = launchState(item);
  const closedBy = item.closed_by === 'sweeper' ? '<p class="small muted">这次启动没有自己收尾，是之后的维护检查代为补记的。</p>' : '';
  return {
    envelope: res.envelope,
    body: `<div class="c-req-h"><div class="req-ic">${ic('activity')}</div><div class="grow"><h2>${esc(KIND[item.kind] || item.kind)} · ${esc(fmtDateTime(item.started_at))}</h2>
      <div class="id">${esc(item.launch_id)}</div></div>${pill(kind, text)}<span class="dur mono">${esc(span(item))}</span></div>
      <div class="launch-body"><dl class="kv"><dt>开始</dt><dd>${esc(fmtDateTime(item.started_at))}</dd>
        <dt>结束</dt><dd>${esc(item.ended_at ? fmtDateTime(item.ended_at) : '仍在运行')}</dd>
        <dt>重连</dt><dd>${item.reconnects} 次</dd><dt>工具调用</dt><dd>${item.requests} 次${item.failed ? `，失败 ${item.failed} 次` : ''}</dd></dl>${closedBy}
      <h5>进程</h5>${attempts(list)}
      <h5>工具调用${truncated ? ' <span class="muted small">（只显示最近 200 条）</span>' : ''}</h5>
      <div class="req-list launch-requests">${requests.map((r) => `<button class="req" ${act('openLaunchReq', r.request_id)}>
        <span class="time">${esc(fmtDateTime(r.created_at))}</span><span><div class="title">${esc(r.title)}</div><div class="tool">${esc(r.tool)}</div></span>
        <span class="end">${requestPill(r)}<span>${esc(r.duration_ms != null ? fmtDuration(r.duration_ms) : '—')}</span></span></button>`).join('')
        || '<div class="muted small empty-filter">这次启动还没有收到工具调用</div>'}</div></div>`,
  };
}

export function launchesView(c, head) {
  const res = c.store.ensure('launches');
  if (!isReady(res)) return head + resourceState(res, '启动记录');
  const { items, total, legacy_requests: legacy, storage } = res.data;
  if (!items.length) {
    return `${head}${storageBar(storage)}<div class="console"><div class="c-empty">${ic('activity')}<h3>还没有按启动分组的记录</h3>
      <p>用 tc 启动服务后，每次启动会显示在这里。</p></div></div>${warningList([res.envelope])}`;
  }
  const id = items.some((x) => x.launch_id === c.ui.launch) ? c.ui.launch : items[0].launch_id;
  const view = detail(c, id);
  return `${head}${storageBar(storage)}<div class="console launch-console">
    <section class="pane"><div class="pane-h">启动记录 <span class="muted">(${items.length}${total > items.length ? ` / ${total}` : ''})</span></div>
      <div class="req-list">${items.map((x) => row(x, x.launch_id === id)).join('')}
      ${legacy ? `<div class="small muted launch-legacy">另有 ${legacy} 次旧版记录里的调用不属于任何一次启动，可在“按请求”中查看。</div>` : ''}</div></section>
    <section class="pane c-center">${view.body}</section>
  </div>${warningList([res.envelope, view.envelope].filter(Boolean))}`;
}

export const actions = {
  openLaunch: (id, e, el, ui, rerender) => { ui.launch = id; rerender(); },
  // Opens the call in the request view even when it is not on the loaded pages.
  openLaunchReq: (id, e, el, ui, rerender) => { ui.req = id; ui.reqPinned = id; ui.reqView = 'list'; rerender(); },
  reqView: (view, e, el, ui, rerender) => { ui.reqView = view; rerender(); },
};
