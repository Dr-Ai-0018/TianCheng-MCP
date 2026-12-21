// Shell, routing and interaction for the control plane UI. Pages are pure
// render functions over the store; this module owns the DOM.

import { createClient } from './api.mjs';
import { createApiSource, createFixtureSource, FIXTURE_SCENARIOS, FIXTURE_SCENARIO_LABELS } from './sources.mjs';
import { createStore } from './store.mjs';
import { REOPEN_CODES, startSync } from './sync.mjs';
import { act, esc, fmtClock, ic, isReady, pathText, reasonText, roundtripState, serviceState, tunnelState } from './view.mjs';
import { NAV, PAGES, ACTIONS } from './pages/index.mjs';

const NONCE_META = 'tiancheng-ui-nonce';

// Which data source this page may use. A page served by the control plane
// (nonce meta present) is always live; fixtures need an explicit
// ?source=fixture on a page that did not come from the control plane.
export function chooseMode({ hasNonce, params }) {
  const wantsFixture = params.get('source') === 'fixture';
  if (hasNonce) return { mode: 'live', ignoredFixture: wantsFixture };
  if (wantsFixture) {
    const scenario = params.get('s');
    return { mode: 'fixture', scenario: scenario in FIXTURE_SCENARIOS ? scenario : 'running' };
  }
  return { mode: 'none' };
}

const $ = (sel, root = document) => root.querySelector(sel);
const ui = {
  page: 'home', req: null, reqFilter: 'all', reqTab: 'params', reqMore: [], presetSel: null,
  setCategory: null, setSel: null, setQ: '', setPending: false, topoSel: 'local_service', homeSetup: false,
  notice: null,
};
let store = null;
let mode = null;
let stopSync = () => {};
let syncStarted = false;
let scheduled = false;

function ctx() {
  const boot = store.ensure('bootstrap');
  return { ui, store, mode, boot, caps: isReady(boot) ? boot.data.capabilities : null };
}

/* ---------------- shell ---------------- */

const SYNC_TEXT = {
  fixture: ['unk', '样例数据 · 不连接实时状态'], starting: ['unk', '正在连接'], polling: ['ok', '每 5 秒检查运行状态'],
  events: ['ok', '实时事件'], degraded: ['bad', '与控制面的连接中断'],
};

function renderStrip(c) {
  const strip = $('#strip');
  if (mode.mode === 'fixture') {
    strip.className = 'sample-strip';
    strip.innerHTML = `<span class="sample-tag">样例数据</span>
      <span class="sample-note">fixture 模式：显示的是冻结的 API v1 样例，不是本机真实状态 · 页面不提供任何修改</span>
      <span class="tiny muted">场景</span>
      <div class="seg seg-dark seg-sm" role="tablist" aria-label="样例场景">${FIXTURE_SCENARIO_LABELS.map(([id, t]) =>
        `<button class="${mode.scenario === id ? 'on' : ''}" ${act('scenario', id)}>${t}</button>`).join('')}</div>`;
    return;
  }
  const [kind, text] = SYNC_TEXT[store.sync.state] || SYNC_TEXT.starting;
  const { resync } = store.sync;
  const last = resync.at ? `已重新同步 ${fmtClock(new Date(resync.at).toISOString())} · ${reasonText(resync.reason)}` : '';
  strip.className = 'sample-strip live-strip';
  strip.innerHTML = `<span class="live-tag">本机控制面</span>
    <span class="sample-note">只读：显示本机真实状态，修改动作尚未开放${mode.ignoredFixture ? ' · 控制面页面不能切换到样例数据' : ''}</span>
    ${last ? `<span class="tiny muted">${esc(last)}</span>` : ''}
    <span class="sync-state ${kind}">${esc(store.sync.state === 'degraded' ? `${text} · ${reasonText(store.sync.reason)}` : text)}</span>`;
}

function renderSide(c) {
  const boot = c.boot;
  const runtime = store.ensure('runtime');
  const facts = isReady(runtime) ? runtime.data : isReady(boot) ? boot.data.runtime : null;
  const workspace = isReady(boot) ? boot.data.instance.workspace : null;
  const name = workspace ? workspace.label : '';
  const health = facts ? [['服务', 'stack', serviceState(facts.service)], ['Tunnel', 'plug', tunnelState(facts.tunnel)],
    ['工具往返', 'activity', roundtripState(facts.mcp_roundtrip)]] : [];
  $('#side').innerHTML = `
    <div class="brand">${ic('sun', 'brand-mark')}<span class="brand-name">天澄</span><span class="brand-sub">TianCheng</span></div>
    <button class="ws-picker" ${act('nav', 'connect')} title="${esc(workspace ? pathText(workspace) : '尚未选择工作区')}">
      <span class="ws-avatar ${name ? '' : 'is-empty'}">${name ? esc(name[0].toUpperCase()) : ic('folder', 'ic-sm')}</span>
      <span class="ws-name">${esc(name || '尚未选择工作区')}</span>
      <span class="ws-path">${esc(workspace ? pathText(workspace) : '完成首次配置后显示')}</span>
      ${ic('updown', 'ic-sm')}
    </button>
    <nav class="nav">${NAV.map(([id, icon, t]) => `<button class="nav-item ${ui.page === id ? 'on' : ''}" ${act('nav', id)}>${ic(icon)}<span>${t}</span></button>`).join('')}</nav>
    <div class="side-health">
      <div class="nav-label">运行状态</div>
      ${health.map(([k, icon, [kind, v]]) => `<div class="health-row">${ic(icon, 'ic-sm')}<span>${k}</span><span class="v ${kind}">${esc(v)}</span></div>`).join('')
        || '<div class="health-row muted">读取中…</div>'}
    </div>
    <div class="side-foot"><span class="mono">${esc(isReady(boot) ? boot.data.ui.version : '')}</span><span>${esc(isReady(boot) ? boot.data.instance.platform : '')}</span></div>`;
}

function renderTop(c) {
  const title = (NAV.find(([id]) => id === ui.page) || NAV[0])[2];
  const workspace = isReady(c.boot) && c.boot.data.instance.workspace;
  $('#top').innerHTML = `
    <div class="crumb"><span>${esc(isReady(c.boot) ? c.boot.data.instance.platform : '')}</span><span class="sep">/</span>${
      workspace ? `<b>${esc(workspace.label)}</b><span class="sep">/</span>` : ''}<span>${esc(title)}</span></div>
    <button class="search-btn" ${act('palette')}>${ic('search', 'ic-sm')}<span>搜索页面或设置</span><kbd>Ctrl K</kbd></button>`;
}

// While the live channel is down the page keeps the last snapshot, but says
// plainly that it is no longer current.

function staleNotice() {
  if (store.sync.state !== 'degraded') return '';
  const at = store.sync.lastOkAt ? fmtClock(new Date(store.sync.lastOkAt).toISOString()) : '—';
  // A lost session never comes back by polling; only reopening the page does.
  const reopen = REOPEN_CODES.includes(store.sync.error && store.sync.error.code);
  return `<div class="callout callout-bad stale-notice">${ic('alert')}<div><b>与控制面的连接中断</b>：${esc(reasonText(store.sync.reason))}。
    下面是 ${esc(at)} 读到的快照，不代表当前状态；${reopen ? '需要重新打开页面才能恢复' : '连接恢复后会自动重新读取'}。${
    store.sync.error ? `<span class="small">${esc(store.sync.error.message)}<span class="code-ref mono">${esc(store.sync.error.code)}</span></span>` : ''}</div></div>`;
}

function renderBlocked(boot) {
  const error = boot.error;
  const reopen = REOPEN_CODES.includes(error.code);
  $('#view').innerHTML = `<div class="blocked">${ic('alert')}<h1>无法读取本机状态</h1><p>${esc(error.message)}</p>
    <p class="mono small muted">${esc(error.code)}</p>
    <p class="small">${reopen ? '请从本机启动器重新打开控制面页面。' : '控制面恢复后刷新页面即可。页面不会用样例数据代替。'}</p></div>`;
}

function render() {
  scheduled = false;
  const c = ctx();
  renderStrip(c);
  renderSide(c);
  renderTop(c);
  if (c.boot.status === 'error') { renderBlocked(c.boot); return; }
  $('#view').innerHTML = staleNotice() + PAGES[ui.page](c);
  if (!syncStarted && isReady(c.boot)) {
    syncStarted = true;
    stopSync = startSync(store);
  }
}
const schedule = () => { if (!scheduled) { scheduled = true; queueMicrotask(render); } };

/* ---------------- modal / toast / palette ---------------- */

function openModal(html, cls = '') {
  $('#modal-root').innerHTML = `<div class="modal-back" data-act="closeModalBack"><div class="modal ${cls}" role="dialog" aria-modal="true">${html}</div></div>`;
  const first = $('#modal-root input');
  if (first) first.focus();
}
const closeModal = () => { $('#modal-root').innerHTML = ''; };
export function toast(text, kind = 'ok') {
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.innerHTML = `${ic(kind === 'warn' ? 'alert' : 'check')}<div>${esc(text)}</div>`;
  $('#toasts').appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

function paletteItems() {
  const items = NAV.map(([id, icon, t]) => ({ icon, label: `前往 ${t}`, hint: '页面', run: () => A.nav(id) }));
  const settings = store.entry('settings');
  if (isReady(settings)) {
    settings.data.settings.forEach((x) => items.push({ icon: 'gear', label: x.label, hint: x.id, run: () => A.openSetting(x.id) }));
  }
  return items;
}
let palIdx = 0;
let palList = [];
function drawPalette() {
  const q = ($('#pal-q')?.value || '').trim().toLowerCase();
  palList = paletteItems().filter((i) => !q || (i.label + i.hint).toLowerCase().includes(q)).slice(0, 12);
  palIdx = Math.min(palIdx, Math.max(0, palList.length - 1));
  $('#pal-list').innerHTML = palList.length ? palList.map((i, n) =>
    `<button class="pal-item ${n === palIdx ? 'on' : ''}" ${act('palRun', n)}>${ic(i.icon)}${esc(i.label)}<span class="h">${esc(i.hint)}</span></button>`).join('')
    : '<div class="empty small">没有匹配项</div>';
}

/* ---------------- actions ---------------- */

const A = {
  ...ACTIONS,
  nav: (page) => { ui.page = page; ui.homeSetup = false; schedule(); window.scrollTo(0, 0); },
  openReq: (id) => { ui.req = id; A.nav('requests'); },
  // Back to the first page: later pages are read again only when asked for.
  reqReload: () => { ui.reqMore = []; store.forget('requestsMore'); store.refresh(['requests']); schedule(); },
  openSetting: (id) => { ui.setSel = id; ui.setPending = false; ui.setQ = ''; ui.setCategory = null; A.nav('settings'); },
  scenario: (s) => { const url = new URL(location.href); url.searchParams.set('s', s); location.assign(url); },
  closeModal: () => closeModal(),
  closeModalBack: (_, e) => { if (e.target.classList.contains('modal-back')) closeModal(); },
  palette: () => {
    openModal(`<div class="palette"><div class="input-wrap">${ic('search')}<input id="pal-q" placeholder="搜索页面或设置…" autocomplete="off"><kbd>Esc</kbd></div><div class="pal-list" id="pal-list"></div></div>`);
    palIdx = 0;
    drawPalette();
  },
  palRun: (n) => { const it = palList[+n]; closeModal(); if (it) it.run(); },
};

function wire() {
  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-act]');
    if (!el || el.disabled) return;
    const fn = A[el.dataset.act];
    if (fn) { e.preventDefault(); fn(el.dataset.arg, e, el, ui, schedule); }
  });
  document.addEventListener('input', (e) => {
    if (e.target.id === 'pal-q') { palIdx = 0; drawPalette(); return; }
    const model = e.target.dataset.model;
    if (model && A[`input_${model}`]) A[`input_${model}`](e.target.value, e, e.target, ui, schedule);
  });
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); A.palette(); return; }
    if (e.key === 'Escape' && $('#modal-root').innerHTML) { closeModal(); return; }
    if ($('#pal-list')) {
      const n = palList.length;
      if (e.key === 'ArrowDown' && n) { palIdx = (palIdx + 1) % n; drawPalette(); e.preventDefault(); }
      if (e.key === 'ArrowUp' && n) { palIdx = (palIdx - 1 + n) % n; drawPalette(); e.preventDefault(); }
      if (e.key === 'Enter' && n) A.palRun(palIdx);
    }
  });
  window.addEventListener('pagehide', () => stopSync());
}

/* ---------------- boot ---------------- */

async function boot() {
  const params = new URLSearchParams(location.search);
  const meta = document.querySelector(`meta[name="${NONCE_META}"]`);
  mode = chooseMode({ hasNonce: Boolean(meta), params });
  if (mode.mode === 'none') {
    $('#strip').remove();
    $('#view').innerHTML = `<div class="blocked">${ic('lock')}<h1>需要由本机控制面打开</h1>
      <p>这个页面只能显示本机控制面提供的真实状态，不会自动改用样例数据。</p>
      <p class="small muted">开发时可以显式加上 <span class="mono">?source=fixture</span> 查看冻结的 API v1 样例。</p></div>`;
    return;
  }
  let source;
  if (mode.mode === 'live') {
    const nonce = meta.content;
    meta.remove();
    source = createApiSource(createClient({ nonce }));
  } else {
    const { FIXTURES } = await import('./fixtures.mjs');
    source = createFixtureSource(FIXTURES, mode.scenario);
  }
  store = createStore(source, { onChange: schedule });
  const page = params.get('p');
  if (page && PAGES[page]) ui.page = page;
  wire();
  render();
}

if (typeof document !== 'undefined' && document.getElementById('view')) boot();
