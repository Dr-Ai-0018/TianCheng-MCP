// 设置: the read-only settings catalogue. Active, next-start and unknown values
// stay separate; a last known value is shown only as history.

import {
  APPLY_MODES, SCOPES, SOURCES, VALUE_STATES, act, actionReason, activeConfigState, closedButton, closedNote, esc, ic, pill,
  reasonText, riskTag, warningList, withData,
} from '../view.mjs';
import { bootGate, pageHead, setupNotice } from './common.mjs';

const TITLE = '设置';
const INTRO = '按任务分组。每项都写清当前值、下次启动值、来源和生效时机；修改仍会进入预览与回执流程。';
const pending = (x) => x.value_state === 'pending_restart' || x.value_state === 'next_start';

function rows(c, d) {
  const q = c.ui.setQ.trim().toLowerCase();
  if (c.ui.setPending) return d.settings.filter(pending);
  if (q) return d.settings.filter((x) => `${x.label} ${x.id} ${x.source.label}`.toLowerCase().includes(q));
  return d.settings.filter((x) => x.category === c.ui.setCategory);
}

const valueText = (v) => (v ? v.display : '—');

function detail(c, x) {
  const unknown = x.value_state === 'runtime_unknown';
  const reason = actionReason(x.commit, 'commit');
  const facts = [
    ['来源', esc(x.source.label)], ['作用域', esc(SCOPES[x.scope] || x.scope)],
    ['优先级', esc(x.precedence.map((k) => SOURCES[k] || k).join(' > ') || '—')], ['生效时机', esc(APPLY_MODES[x.apply_mode] || x.apply_mode)],
    ['需要重启', x.restart_required ? '是' : '否'], ['影响已有 run', x.affects_existing_runs ? '是' : '否'],
    ['依赖', esc(x.depends_on.join('、') || '无')], ['前置条件', esc(x.prerequisites.join('；') || '无')],
    ['影响范围', esc(x.affects.join('；') || '—')], ['恢复默认', esc(x.reset_target ? x.reset_target.display : '—')],
    ['适用平台', esc(x.platforms.join(' / '))], ['TUI 入口', `<span class="mono">${esc(x.legacy_entry || '—')}</span>`],
  ];
  return `<section class="card set-detail">
    <div class="sd-h"><div class="grow"><h3>${esc(x.label)}</h3><div class="mono small muted">${esc(x.id)}</div></div>${riskTag(x.risk)}</div>
    <div class="sd-vals">
      <div><span class="k">当前有效值</span><span class="v ${unknown ? 'muted' : ''}">${unknown ? '未知' : esc(valueText(x.active_value))}</span>
        <span class="s">${unknown ? (x.last_known_active_value ? `最近一次已知：${esc(x.last_known_active_value.display)}（仅供参考）` : '读不到运行中的值') : 'active · 运行中的值'}</span></div>
      <div><span class="k">下次启动值</span><span class="v">${esc(valueText(x.next_start_value))}</span>
        <span class="s ${pending(x) ? 'warn-text' : ''}">${unknown ? '按当前配置文件' : esc(VALUE_STATES[x.value_state])}</span></div>
    </div>
    <p class="small sd-explain">${esc(x.explanation)}</p>
    ${x.validation_errors.map((f) => `<div class="callout callout-bad">${ic('alert')}<div>${esc(f.message)} <span class="mono small">${esc(f.code)}</span></div></div>`).join('')}
    ${x.redacted ? `<div class="callout">${ic('lock')}<div>这一项的值已脱敏，只显示摘要。</div></div>` : ''}
    <dl class="detail-list">${facts.map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</dl>
    <div class="sd-f">${closedButton('修改…', null, reason, 'btn-primary btn-sm')}${closedNote(reason)}</div>
  </section>`;
}

function catalog(c, d) {
  const chosen = d.settings.find((s) => s.id === c.ui.setSel);
  if (chosen && !c.ui.setQ && !c.ui.setPending) c.ui.setCategory = chosen.category;
  if (!d.categories.some((g) => g.category_id === c.ui.setCategory)) c.ui.setCategory = d.categories[0].category_id;
  const list = rows(c, d);
  const sel = chosen || list[0];
  const group = d.categories.find((g) => g.category_id === c.ui.setCategory);
  const count = d.settings.filter(pending).length;
  const title = c.ui.setPending ? '待生效的修改' : c.ui.setQ ? `搜索“${esc(c.ui.setQ)}”` : esc(group.label);
  const [acKind, acText] = activeConfigState(d.active_config);
  return `<div class="set-layout">
    <aside class="set-nav">
      <div class="input-wrap">${ic('search', 'ic-sm')}<input data-model="setQ" value="${esc(c.ui.setQ)}" placeholder="搜索名称、ID 或来源"></div>
      <button class="grp ${c.ui.setPending ? 'on' : ''}" ${act('setPending')}>${ic('clock')}<span class="t">待生效的修改</span><span class="count attn">${count}</span></button>
      <div class="nav-label">分组</div>
      ${d.categories.map((g) => `<button class="grp ${!c.ui.setPending && !c.ui.setQ && c.ui.setCategory === g.category_id ? 'on' : ''}" ${act('setCategory', g.category_id)} title="${esc(g.description)}">${ic('gear')}<span class="t">${esc(g.label)}</span></button>`).join('')}
    </aside>
    <section class="set-main">
      <div class="set-list-h"><h2>${title}</h2>${!c.ui.setPending && !c.ui.setQ ? `<p>${esc(group.description)}</p>` : ''}</div>
      ${d.active_config.state === 'runtime_unknown' ? `<div class="callout set-unknown">${ic('info')}<div>${esc(reasonText(d.active_config.reason_code))}，“当前值”显示为<b>未知</b>；下次启动值仍然准确。</div></div>`
        : `<div class="small muted set-active">${pill(acKind, `运行中的配置${acText}`)}</div>`}
      <div class="card set-list">
      ${list.length ? list.map((r) => `<button class="set-item ${sel && r.id === sel.id ? 'on' : ''}" ${act('setSel', r.id)}>
        <span class="lbl"><span class="n">${esc(r.label)}</span><span class="id">${esc(r.id)}</span></span>
        <span class="v">${pending(r) ? pill('warn', '待生效') : ''}<span class="${r.active_value ? '' : 'muted'}">${r.active_value ? esc(r.active_value.display) : '未知'}</span>${ic('chevR', 'ic-sm')}</span></button>`).join('')
        : `<div class="empty">${ic('search')}<h3>没有匹配的设置</h3><p class="small">试试设置 ID，例如 media.images。</p></div>`}
      </div>
    </section>
    ${sel ? detail(c, sel) : ''}
  </div>`;
}

export function settings(c) {
  const gated = bootGate(c, TITLE, INTRO);
  if (gated) return gated;
  const res = c.store.ensure('settings');
  return `${pageHead(TITLE, INTRO)}${setupNotice(c)}${withData(res, '设置目录', (d) => catalog(c, d))}${warningList([res.envelope])}`;
}

export const actions = {
  setCategory: (g, e, el, ui, rerender) => { Object.assign(ui, { setCategory: g, setPending: false, setQ: '', setSel: null }); rerender(); },
  setPending: (_, e, el, ui, rerender) => { Object.assign(ui, { setPending: !ui.setPending, setQ: '', setSel: null }); rerender(); },
  setSel: (id, e, el, ui, rerender) => { ui.setSel = id; rerender(); },
  input_setQ: (v, e, el, ui, rerender) => {
    Object.assign(ui, { setQ: v, setPending: false, setSel: null });
    rerender();
    queueMicrotask(() => { const input = document.querySelector('[data-model="setQ"]'); if (input) { input.focus(); input.setSelectionRange(v.length, v.length); } });
  },
};
