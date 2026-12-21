// 权限预设: the capability matrix as the backend reports it. Selecting a
// column only compares it with the active preset; applying and overrides go
// through prepare/commit, which this phase does not open.

import {
  DOMAINS, LEVELS, VALUE_STATES, act, actionReason, closedButton, closedNote, esc, ic, levelMark, levelTag, pill,
  reasonText, riskTag, warningList, withData,
} from '../view.mjs';
import { bootGate, pageHead, setupNotice } from './common.mjs';

const TITLE = '权限预设';
const INTRO = '决定 ChatGPT 和本地 Agent 能在这台电脑上做什么。预设描述的是<b>能力边界</b>，不是套餐等级；“安全”可以修改工作区文件，并不是只读。';

function compare(d, fromId, toId) {
  const from = d.presets.find((p) => p.preset_id === fromId);
  const to = d.presets.find((p) => p.preset_id === toId);
  if (!from || !to || from === to) return null;
  const up = [];
  const down = [];
  d.capability_catalog.forEach((cap) => {
    const a = from.capabilities[cap.capability_id];
    const b = to.capabilities[cap.capability_id];
    const delta = LEVELS[b.level].rank - LEVELS[a.level].rank;
    if (delta > 0) up.push([cap, a, b]);
    if (delta < 0) down.push([cap, a, b]);
  });
  return { from, to, up, down };
}

function matrix(d, selId) {
  const { active_preset_id: active, next_start_preset_id: next } = d.state;
  const rows = d.capability_catalog.filter((cap) => cap.preset_dependent);
  const indep = d.capability_catalog.filter((cap) => !cap.preset_dependent);
  const last = rows.length - 1;
  return `<div class="mx-scroll"><div class="matrix">
    <div class="mx-corner"><span class="small muted">点击一列查看与当前预设的差异</span></div>
    ${d.presets.map((p) => `<div class="mx-head ${selId === p.preset_id ? 'col-sel' : ''}" ${act('selPreset', p.preset_id)}>
      <div class="badges">${active === p.preset_id ? pill('ok', '当前使用') : ''}${next && next !== active && next === p.preset_id ? pill('warn', '下次启动') : ''}${
        p.recommended && active !== p.preset_id ? '<span class="badge">推荐</span>' : ''}</div>
      <div class="n">${esc(p.label)}${selId === p.preset_id ? `<span class="sel-check">${ic('check')}</span>` : ''}</div><div class="d">${esc(p.description)}</div>
      <div class="map">${esc(p.backend.profile)}${p.backend.command_preset ? ` · ${esc(p.backend.command_preset)}` : ''}${p.backend.grants ? ' · GRANTS' : ''}</div></div>`).join('')}
    ${rows.map((cap, i) => `<div class="mx-cap"><div><div class="n">${esc(cap.label)}</div><div class="s">${esc(cap.description)}</div></div></div>
      ${d.presets.map((p) => `<div class="mx-cell ${selId === p.preset_id ? 'col-sel' : ''} ${i === last ? 'last' : ''}" ${act('selPreset', p.preset_id)}>${levelTag(p.capabilities[cap.capability_id])}</div>`).join('')}`).join('')}
  </div>
  <div class="mx-foot">${ic('info')}<span>这张表是各预设的定义，不是本机检测结果；列出的程序是候选，不保证本机已安装或可用；本机命令策略的增删和覆盖不在表内。</span></div>
  ${indep.length ? `<div class="mx-foot">${levelMark('independent')}<span><b>${indep.map((cap) => esc(cap.label)).join('、')}</b> 不随预设变化，在 设置 · 文件与媒体 中单独开启。</span></div>` : ''}
  </div>`;
}

function preview(c, d, selId) {
  const sel = d.presets.find((p) => p.preset_id === selId);
  const active = d.state.active_preset_id;
  const reason = actionReason(c.caps.presets, 'prepare');
  const diff = active ? compare(d, active, selId) : null;
  const item = ([cap, from, to]) => `<div class="impact-item"><span class="grow">${esc(cap.label)}</span>${levelTag({ ...from, detail: null })}<span class="arrow">→</span>${levelTag({ ...to, detail: null })}</div>`;
  let body;
  if (!active) {
    body = `<div class="callout">${ic('info')}<div>当前使用的预设未知${d.state.reason_code ? `：${esc(reasonText(d.state.reason_code))}` : ''}，无法比较差异。</div></div>`;
  } else if (!diff) {
    body = `<div class="callout">${ic('info')}<div>这就是当前使用的预设（${esc(VALUE_STATES[d.state.value_state])}）。</div></div>`;
  } else {
    body = `${diff.up.length ? `<div class="impact-sec"><h4>将打开或扩大（${diff.up.length}）</h4>${diff.up.map(item).join('')}</div>` : ''}
      ${diff.down.length ? `<div class="impact-sec"><h4>将关闭或收窄（${diff.down.length}）</h4>${diff.down.map(item).join('')}</div>` : ''}
      ${!diff.up.length && !diff.down.length ? `<div class="callout">${ic('info')}<div>与当前预设的能力等级相同。</div></div>` : ''}
      <p class="small muted">这是页面按能力矩阵做的对比；正式的影响预览、备份和回执由后端在提交流程中生成。</p>`;
  }
  return `<section class="card card-pad"><div class="card-h"><h3>与当前预设对比：${esc(sel.label)}</h3><div class="right">${riskTag(sel.risk)}</div></div>
    ${body}
    ${sel.warnings.map((w) => `<div class="callout callout-warn preset-warn">${ic('alert')}<div>${esc(w.message)}</div></div>`).join('')}
    <div class="row preset-apply">${closedButton(`应用「${sel.label}」`, null, reason, 'btn-primary')}${closedNote(reason)}</div></section>`;
}

function overrides(c, d) {
  return `<section class="card card-pad"><div class="card-h"><h3>自定义覆盖</h3></div>
    ${d.overrides.map((o) => `<div class="ov"><button class="switch ${o.risk === 'high' ? 'danger' : ''}" disabled aria-label="${esc(o.label)}"></button>
      <div class="grow"><div class="t">${esc(o.label)}</div><div class="d">${esc(o.description)}</div>
        <div class="d">${levelTag(o.sets)} ${closedNote(actionReason(o.commit, 'commit'))}</div></div>
      <span class="ov-meta"><span class="tag">${esc(DOMAINS[o.domain] || o.domain)}</span>${riskTag(o.risk)}${o.expands_privilege ? '<span class="tag risk-high">扩大权限</span>' : ''}</span></div>`).join('')}
  </section>`;
}

export function presets(c) {
  const gated = bootGate(c, TITLE, INTRO);
  if (gated) return gated;
  const res = c.store.ensure('presets');
  return `${pageHead(TITLE, INTRO)}${setupNotice(c)}${withData(res, '权限预设', (d) => {
    const selId = d.presets.some((p) => p.preset_id === c.ui.presetSel) ? c.ui.presetSel
      : d.state.active_preset_id || (d.presets.find((p) => p.recommended) || d.presets[0]).preset_id;
    return `${matrix(d, selId)}
      <div class="callout callout-warn mx-note">${ic('alert')}<div><b>路径 jail 不等于操作系统沙箱。</b>一旦开放普通命令，命令本身可能联网、读取工作区外文件或启动其他程序，所以“命令内的网络”标为<b>无法限制</b>。</div></div>
      <div class="preset-bottom">${overrides(c, d)}${preview(c, d, selId)}</div>`;
  })}${warningList([res.envelope])}`;
}

export const actions = {
  selPreset: (id, e, el, ui, rerender) => { ui.presetSel = id; rerender(); },
};
