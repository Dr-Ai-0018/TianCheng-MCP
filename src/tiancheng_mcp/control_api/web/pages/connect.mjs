// 连接与启动: runtime facts, the verified-segment topology and secret status.

import {
  SECRET_KINDS, SOURCES, act, actionReason, activeConfigState, closedButton, closedNote, connectionState, esc, fmtClock,
  fmtDateTime, ic, isReady, pathText, pill, reasonText, roundtripState, serviceState, tunnelState, warningList, withData,
} from '../view.mjs';
import { bootGate, pageHead, setupNotice } from './common.mjs';

const TITLE = '连接与启动';
const INTRO = '每条连线只代表经过验证的那一段。Tunnel 已连接，不代表 MCP 工具往返、Agent 或文件传输都已经验收。';
const NODE_ICONS = { local_service: 'stack', tunnel_client: 'plug', tunnel: 'cloud', mcp_roundtrip: 'activity', agent_runtime: 'bot' };

function factsCard(rt) {
  const rows = [['本机服务', serviceState(rt.service), rt.service], ['Tunnel', tunnelState(rt.tunnel), rt.tunnel],
    ['MCP 工具往返', roundtripState(rt.mcp_roundtrip), rt.mcp_roundtrip], ['运行中的生效配置', activeConfigState(rt.active_config), rt.active_config]];
  return `<section class="card card-pad"><div class="card-h">${ic('activity')}<h3>运行事实</h3><div class="right"><span class="small muted">来自控制面的运行状态读取</span></div></div>
    <dl class="detail-list facts-list">${rows.map(([label, [kind, text], fact]) => `<div><dt>${label}</dt><dd>${pill(kind, text)}
      ${fact.reason_code ? `<span class="small muted">${esc(reasonText(fact.reason_code))}</span>` : ''}<span class="small muted fact-time">${esc(fmtClock(fact.observed_at))}</span></dd></div>`).join('')}</dl></section>`;
}

function topology(c, d) {
  const nodes = Object.fromEntries(d.nodes.map((n) => [n.node_id, n]));
  const sel = nodes[c.ui.topoSel] || d.nodes[0];
  const kindOf = (state) => connectionState({ state })[0];
  const edge = (a, b) => {
    const e = d.edges.find((x) => (x.from_node === a && x.to_node === b) || (x.from_node === b && x.to_node === a));
    return e ? `<div class="edge ${kindOf(e.state)}"><i></i><span>${esc(e.label || '')}</span></div>` : '<div class="edge unk"><i></i><span>未报告</span></div>';
  };
  const node = (id) => {
    const n = nodes[id];
    if (!n) return '';
    const [kind, text] = connectionState(n);
    return `<button class="node ${kind} ${sel === n ? 'sel' : ''}" ${act('topoSel', id)}><span class="node-tile">${ic(NODE_ICONS[id])}</span>
      <span class="t">${esc(n.label)}</span>${pill(kind, text)}<span class="meta">${esc(n.version || (n.path ? n.path.label : '') || '')}</span>
      ${n.failure ? `<span class="reason">${esc(n.failure.message)}</span>` : ''}</button>`;
  };
  const vedge = nodes.agent_runtime ? `<div class="vedge ${kindOf((d.edges.find((x) => x.to_node === 'agent_runtime') || { state: 'unknown' }).state)}"></div>` : '';
  const roundtrip = nodes.mcp_roundtrip;
  const [selKind, selText] = connectionState(sel);
  const reason = actionReason(c.caps.connection, 'prepare');
  return `<div class="card topo">
    <div class="topo-grid">
      <div class="topo-col">${node('local_service')}${vedge}${node('agent_runtime')}</div>
      ${edge('local_service', 'tunnel_client')}${node('tunnel_client')}${edge('tunnel_client', 'tunnel')}${node('tunnel')}
    </div>
    <div class="topo-legend"><span><i class="ok"></i>已验证</span><span><i class="warn"></i>部分可用 / 未验证</span><span><i class="bad"></i>失败</span><span><i class="unk"></i>未知</span>
      <span class="grow"></span>${roundtrip ? `<span>MCP 工具往返</span>${pill(...connectionState(roundtrip))}` : ''}</div>
  </div>
  <section class="card node-detail">
    <div class="card-h"><span class="node-tile sm">${ic(NODE_ICONS[sel.node_id])}</span><h3>${esc(sel.label)}</h3>${pill(selKind, selText)}
      <div class="right">${sel.next_action ? closedButton(reasonText(sel.next_action), null, reason, 'btn-sm') : ''}</div></div>
    <dl class="detail-list">
      <div><dt>最近检查</dt><dd>${esc(fmtClock(sel.checked_at))}</dd></div><div><dt>版本</dt><dd>${esc(sel.version || '—')}</dd></div>
      <div><dt>位置</dt><dd class="mono small">${esc(pathText(sel.path))}</dd></div><div><dt>配置来源</dt><dd>${esc(sel.source ? SOURCES[sel.source] || sel.source : '—')}</dd></div>
      <div><dt>原因</dt><dd>${sel.failure ? `<span class="risk-high">${esc(sel.failure.message)}</span> <span class="mono small muted">${esc(sel.failure.code)}</span>`
        : sel.reason_code ? esc(reasonText(sel.reason_code)) : '<span class="muted">无</span>'}</dd></div>
    </dl>
  </section>`;
}

function secretsCard(c, d) {
  const reason = actionReason(c.caps.secrets, 'replace');
  return `<section class="card card-pad"><div class="card-h">${ic('key')}<h3>Tunnel 与密钥</h3><div class="right">${closedButton('替换密钥', null, reason, 'btn-sm')}</div></div>
    <dl class="kv"><dt>Tunnel ID</dt><dd class="mono">${esc(d.tunnel_id || '—')}</dd>
    ${d.secrets.some((s) => s.secret_kind === 'tunnel_runtime_secret') ? '' : `<dt>Tunnel 运行密钥</dt><dd>${pill('unk', '状态未知')}</dd>`}
    ${d.secrets.map((s) => `<dt>${esc(SECRET_KINDS[s.secret_kind] || s.secret_kind)}</dt><dd>${s.configured ? pill('ok', '已保存') : pill('unk', '未保存')}
      <span class="small muted">${s.length != null ? `长度 ${s.length} · ` : ''}${esc(s.source ? SOURCES[s.source] || s.source : '')}${s.updated_at ? ` · 更新于 ${esc(fmtDateTime(s.updated_at))}` : ''} · 值不显示</span></dd>`).join('')}</dl>
    <p class="small muted">这里表示 tc 下次启动能否找到密钥，不代表运行中的服务正在使用它；在其他窗口临时设置的环境变量这里看不到。</p>
    <p class="small muted">密钥只能写入或替换，控制面从不返回原文。${closedNote(reason)}</p></section>`;
}

function lifecycleCard(c) {
  const cap = c.caps.runtime;
  const buttons = [['start', '启动', 'play'], ['stop', '停止', 'stop'], ['restart', '重启', 'refresh'], ['check', '检查连接准备', 'activity']]
    .filter(([name]) => name in cap.actions || name === 'restart')
    .map(([name, label, icon]) => closedButton(label, icon, actionReason(cap, name)));
  return `<section class="card card-pad"><div class="card-h">${ic('activity')}<h3>服务生命周期</h3></div>
    <div class="row wrap">${buttons.join('')}</div><p class="small muted lifecycle-note">${closedNote(actionReason(cap, 'start'))}</p></section>`;
}

export function connect(c) {
  // An unusable next-start path must not hide a service that is still running.
  const gated = bootGate(c, TITLE, INTRO);
  if (gated) return gated;
  const runtime = c.store.ensure('runtime');
  const rt = isReady(runtime) ? runtime.data : c.boot.data.runtime;
  const conn = c.store.ensure('connection');
  return `${pageHead(TITLE, INTRO)}
  ${setupNotice(c)}
  ${factsCard(rt)}
  ${withData(conn, '连接拓扑', (d) => topology(c, d))}
  <div class="conn-grid">${withData(conn, 'Tunnel 与密钥状态', (d) => secretsCard(c, d))}${lifecycleCard(c)}</div>
  ${warningList([runtime.envelope, conn.envelope])}`;
}

export const actions = {
  topoSel: (id, e, el, ui, rerender) => { ui.topoSel = id; rerender(); },
};
