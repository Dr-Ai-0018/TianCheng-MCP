// Node tests for the control plane UI modules (run by tests/test_control_web_ui.py).
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, createClient, parseEnvelope } from '../../src/tiancheng_mcp/control_api/web/api.mjs';
import { chooseMode } from '../../src/tiancheng_mcp/control_api/web/app.mjs';
import { FIXTURES } from '../../src/tiancheng_mcp/control_api/web/fixtures.mjs';
import { PAGES } from '../../src/tiancheng_mcp/control_api/web/pages/index.mjs';
import { FIXTURE_SCENARIOS, createApiSource, createFixtureSource } from '../../src/tiancheng_mcp/control_api/web/sources.mjs';
import { createStore } from '../../src/tiancheng_mcp/control_api/web/store.mjs';
import { classifySignal, startSync } from '../../src/tiancheng_mcp/control_api/web/sync.mjs';

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const uiState = (extra = {}) => ({
  page: 'home', req: null, reqFilter: 'all', reqTab: 'params', presetSel: null, setCategory: null, setSel: null,
  setQ: '', setPending: false, topoSel: 'local_service', ...extra,
});

// Render until every resource the page asked for has settled.
async function renderSettled(store, page, ui = uiState()) {
  let html = '';
  for (let i = 0; i < 20; i += 1) {
    const boot = store.ensure('bootstrap');
    const ctx = { ui, store, mode: { mode: store.source.mode }, boot, caps: boot.data ? boot.data.capabilities : null };
    const next = PAGES[page](ctx);
    await tick();
    if (next === html && !next.includes('正在读取')) return next;
    html = next;
  }
  return html;
}

const BROKEN = /undefined|\[object Object\]|NaN|\bnull\b/;

test('every page renders every fixture scenario without leaking undefined values', async () => {
  for (const scenario of Object.keys(FIXTURE_SCENARIOS)) {
    for (const page of Object.keys(PAGES)) {
      const store = createStore(createFixtureSource(FIXTURES, scenario));
      const html = await renderSettled(store, page);
      assert.doesNotMatch(html, BROKEN, `${scenario}/${page}`);
      assert.ok(html.length > 200, `${scenario}/${page} rendered nothing`);
    }
  }
});

test('request details render for every listed request and every inspector tab', async () => {
  const requests = FIXTURES['requests/running.json'].data.items;
  for (const item of requests) {
    for (const tab of ['params', 'ids', 'approvals']) {
      const store = createStore(createFixtureSource(FIXTURES, 'running'));
      const html = await renderSettled(store, 'requests', uiState({ page: 'requests', req: item.request_id, reqTab: tab }));
      assert.doesNotMatch(html, BROKEN, `${item.request_id}/${tab}`);
      const detail = Object.values(FIXTURES).some((f) => f.data && f.data.summary && f.data.summary.request_id === item.request_id);
      if (!detail) assert.match(html, /UI_FIXTURE_MISSING/);
    }
  }
});

test('the unknown-outcome request offers no replay and says so', async () => {
  const store = createStore(createFixtureSource(FIXTURES, 'stopped'));
  const unknown = FIXTURES['requests/stopped.json'].data.items.find((r) => r.state === 'outcome_unknown');
  const html = await renderSettled(store, 'requests', uiState({ page: 'requests', req: unknown.request_id }));
  assert.match(html, /不会自动重放/);
  assert.match(html, /disabled[^>]*>.*发起新请求/s);
});

test('values the control plane cannot read render as unknown with their reason, not as zero or empty', async () => {
  const home = await renderSettled(createStore(createFixtureSource(FIXTURES, 'unobserved')), 'home');
  assert.match(home, /重启后生效的设置数未知：控制面读不到运行中的生效配置/);
  assert.match(home, /未知<\/div><div class="l">待审批<\/div><div class="l muted">待审批的外部授权只在服务内存中/);
  assert.match(home, /未知<\/div><div class="l">[^<]*以来的请求<\/div><div class="l muted">控制面尚未接入请求记录/);
  assert.match(home, /最近请求未知：控制面尚未接入请求记录/);
  assert.match(home, /当前使用的预设未知：控制面不读取 Tunnel profile/);
  // The restart count is unknown because the active snapshot is: the runtime facts say the same.
  assert.match(home, /运行中的生效配置<\/dt><dd>.*控制面读不到运行中的生效配置/s);
  assert.doesNotMatch(home, /还没有请求记录|pendingSettings|>—<\/div><div class="l">[^<]*以来的请求/);
  // No borrowed connection file claims a verified round trip the scenario does not have.
  const connect = await renderSettled(createStore(createFixtureSource(FIXTURES, 'unobserved')), 'connect', uiState({ page: 'connect' }));
  assert.match(connect, /UI_FIXTURE_MISSING|无法自动探测/);
  const roundtripBadge = connect.split('<span>MCP 工具往返</span>')[1].split('</div>')[0];
  assert.match(roundtripBadge, /未验证/);
  assert.doesNotMatch(roundtripBadge, /已验证/);
  const presets = await renderSettled(createStore(createFixtureSource(FIXTURES, 'unobserved')), 'presets', uiState({ page: 'presets' }));
  assert.match(presets, /控制面不读取 Tunnel profile/);
  assert.doesNotMatch(presets, /EXEC/);
  // Read values keep their old rendering.
  const running = await renderSettled(createStore(createFixtureSource(FIXTURES, 'running')), 'home');
  assert.match(running, /另有 2 项设置重启后生效/);
  assert.doesNotMatch(running, /未知：/);
});

test('an off host shell keeps its explanation in the matrix and on the workbench', async () => {
  const html = await renderSettled(createStore(createFixtureSource(FIXTURES, 'running')), 'presets', uiState({ page: 'presets' }));
  const row = html.split('<div class="n">宿主 Shell</div>')[1].split('class="mx-cap"')[0];
  const cells = row.split('class="mx-cell').slice(1);
  assert.equal(cells.length, 4);
  assert.doesNotMatch(cells[0], /Shell/);
  for (const cell of [cells[1], cells[2]]) assert.match(cell, /关闭 · 未直接列入名单；已开放命令仍可启动 Shell/);
  assert.match(cells[3], /以 MCP 服务运行账户执行，无额外 Shell 确认/);
  assert.match(html, /balanced 名单，不限定参数模板/);
  assert.match(html, /不是本机检测结果；列出的程序是候选，不保证本机已安装或可用；本机命令策略的增删和覆盖不在表内/);
  assert.doesNotMatch(html, /需单独确认|参数不限/);
  // The running fixture knows the active preset, so the workbench lists its cells too.
  const home = await renderSettled(createStore(createFixtureSource(FIXTURES, 'running')), 'home');
  assert.match(home, /宿主 Shell<\/span><span class="muted">关闭 · 未直接列入名单；已开放命令仍可启动 Shell/);
});

test('connection distinguishes an unknown secret from confirmed absence and presence', async () => {
  for (const configured of [null, false, true]) {
    const fixtures = structuredClone(FIXTURES);
    fixtures['connection/unobserved.json'].data.secrets = configured === null ? [] : [{
      secret_kind: 'tunnel_runtime_secret', configured, length: null, source: configured ? 'environment' : null,
      updated_at: null, value: null,
    }];
    const html = await renderSettled(createStore(createFixtureSource(fixtures, 'unobserved')), 'connect');
    const secretPanel = html.split('<h3>Tunnel 与密钥</h3>')[1].split('</section>')[0];
    assert.match(secretPanel, /Tunnel 运行密钥/);
    assert.match(secretPanel, configured === null ? /状态未知/ : configured ? /已保存/ : /未保存/);
    if (configured === null) assert.doesNotMatch(secretPanel, /已保存|未保存/);
    assert.match(secretPanel, /不代表运行中的服务正在使用它/);
    assert.match(secretPanel, /其他窗口临时设置的环境变量这里看不到/);
    assert.doesNotMatch(secretPanel, /长度/);
    assert.doesNotMatch(html, BROKEN);
  }
});

test('observed connection labels keep runtime verification separate from next-start paths', async () => {
  const html = await renderSettled(createStore(createFixtureSource(FIXTURES, 'unobserved')), 'connect');
  assert.match(html, /tunnel-client（下次启动配置）/);
  assert.match(html, /MCP 请求（当前运行）/);
  assert.match(html, /控制面无法单独确认 MCP 服务/);
  assert.match(html, /<dt>原因<\/dt>/);
  assert.doesNotMatch(html, /<dt>失败原因<\/dt>|UI_FIXTURE_MISSING|local_service_not_probed/);
});

test('an unusable next-start client path keeps the connection page and its running facts visible', async () => {
  const fixtures = structuredClone(FIXTURES);
  fixtures['bootstrap/unobserved.json'].data.instance.setup_completed = false;
  const client = fixtures['connection/unobserved.json'].data.nodes.find((n) => n.node_id === 'tunnel_client');
  Object.assign(client, { reason_code: 'next_start_client_unavailable', path: null });
  const ui = uiState({ page: 'connect', topoSel: 'tunnel_client' });
  const html = await renderSettled(createStore(createFixtureSource(fixtures, 'unobserved')), 'connect', ui);
  assert.match(html, /配置尚未完成/);
  assert.match(html, /运行事实/);
  assert.match(html, /下次启动会失败/);
  assert.match(html, /状态未知/);
  assert.doesNotMatch(html, /暂时没有可显示的真实状态/);
  assert.doesNotMatch(html, BROKEN);

  const firstrun = await renderSettled(createStore(createFixtureSource(FIXTURES, 'firstrun')), 'connect', ui);
  assert.match(firstrun, /配置尚未完成/);
  assert.match(firstrun, /未配置/);
  assert.doesNotMatch(firstrun, /UI_FIXTURE_MISSING/);

  const configured = await renderSettled(createStore(createFixtureSource(FIXTURES, 'unobserved')), 'connect', ui);
  assert.doesNotMatch(configured, /配置尚未完成/);
  assert.match(configured, /只检查了配置的路径|client_path_only/);
});

test('incomplete setup keeps a running workbench and the other pages, with the checks one click away', async () => {
  const fixtures = structuredClone(FIXTURES);
  fixtures['bootstrap/running.json'].data.instance.setup_completed = false;
  const store = () => createStore(createFixtureSource(fixtures, 'running'));
  const home = await renderSettled(store(), 'home');
  assert.match(home, /配置尚未完成/);
  assert.match(home, /服务运行中/);
  assert.match(home, /最近请求/);
  assert.match(home, /data-act="openSetup"/);
  assert.doesNotMatch(home, /首次配置/);

  const checks = await renderSettled(store(), 'home', uiState({ homeSetup: true }));
  assert.match(checks, /<h1>环境检查<\/h1>/);
  assert.match(checks, /data-act="closeSetup"/);
  assert.doesNotMatch(checks, /setup-steps|首次配置/);

  for (const [page, content] of [['presets', /路径 jail/], ['requests', /请求列表/], ['settings', /data-act="setCategory"|setting/]]) {
    const html = await renderSettled(store(), page, uiState({ page }));
    assert.match(html, /配置尚未完成/, page);
    assert.match(html, content, page);
    assert.doesNotMatch(html, /暂时没有可显示的真实状态|BROKEN/, page);
  }

  // A stopped first run still opens on the setup checks, and the other pages open too.
  const firstrun = await renderSettled(createStore(createFixtureSource(FIXTURES, 'firstrun')), 'home');
  assert.match(firstrun, /<h1>首次配置<\/h1>/);
  for (const page of ['presets', 'requests', 'settings']) {
    const html = await renderSettled(createStore(createFixtureSource(FIXTURES, 'firstrun')), page, uiState({ page }));
    assert.match(html, /配置尚未完成/, page);
    assert.doesNotMatch(html, /UI_FIXTURE_MISSING|暂时没有可显示的真实状态/, page);
    assert.doesNotMatch(html, BROKEN, page);
  }
});

test('home shows an unknown preset without depending on its catalogue', async () => {
  for (const [scenario, catalogue, unknown] of [
    ['unobserved', false, true], ['unobserved', true, true], ['running', false, false],
  ]) {
    const fixtures = structuredClone(FIXTURES);
    const bootstrap = fixtures[FIXTURE_SCENARIOS[scenario].bootstrap];
    bootstrap.data.capabilities.presets = {
      catalog: catalogue, prepare: false, commit: false, reason: catalogue ? 'read_only_phase' : 'not_implemented',
    };
    const backing = createFixtureSource(fixtures, scenario);
    const calls = [];
    const source = { mode: 'live', async load(key, param) {
      calls.push(key);
      if (key === 'presets') throw new Error('the catalogue is unavailable');
      return backing.load(key, param);
    } };
    const html = await renderSettled(createStore(source), 'home');
    const panel = html.split('<h3>当前预设能做什么</h3>')[1].split('</section>')[0];
    if (unknown) {
      assert.match(panel, /当前使用的预设未知：控制面不读取 Tunnel profile/);
      assert.doesNotMatch(panel, /not_implemented|UI_INVALID_RESPONSE|正在读取/);
    } else {
      assert.match(panel, /权限预设暂不可用/);
    }
    assert.ok(!calls.includes('presets'), `${scenario}/${catalogue} must not request a catalogue`);
  }
});

test('an empty partial request history keeps its coverage warning', async () => {
  const fixtures = structuredClone(FIXTURES);
  const page = fixtures['requests/running.json'];
  page.data.items = [];
  page.data.total_estimate = 0;
  page.warnings.push({ code: 'REQUEST_HISTORY_PARTIAL', message: '同步工具调用和外部目录申请尚未接入。', field: null });
  const html = await renderSettled(createStore(createFixtureSource(fixtures, 'running')), 'requests');
  assert.match(html, /REQUEST_HISTORY_PARTIAL/);
  assert.match(html, /同步工具调用和外部目录申请尚未接入/);
});

function pagedSource(more) {
  const fixtures = structuredClone(FIXTURES);
  const first = fixtures['requests/running.json'];
  first.data.next_cursor = 'pc_first';
  const base = createFixtureSource(fixtures, 'running');
  return { ...base, load: async (key, param) => (key === 'requestsMore' ? more(param, first) : base.load(key, param)) };
}

test('load more appends later pages once and says filters cover loaded rows only', async () => {
  const source = pagedSource(async (cursor, first) => {
    assert.equal(cursor, 'pc_first');
    const extra = { ...first.data.items[0], request_id: 'req_more_only', title: '后一页的请求' };
    return { ...structuredClone(first), data: { ...first.data, items: [first.data.items[0], extra], next_cursor: null } };
  });
  const count = FIXTURES['requests/running.json'].data.items.length;
  const before = await renderSettled(createStore(source), 'requests', uiState({ page: 'requests', reqMore: [] }));
  assert.match(before, /data-act="reqMore" data-arg="pc_first"/);
  assert.match(before, new RegExp(`筛选只作用于已载入的 ${count} 行`));
  const after = await renderSettled(createStore(source), 'requests', uiState({ page: 'requests', reqMore: ['pc_first'] }));
  assert.match(after, /后一页的请求/);
  assert.match(after, new RegExp(`筛选只作用于已载入的 ${count + 1} 行`));
  assert.doesNotMatch(after, /data-act="reqMore"/);
  const api = createApiSource({ get: async (route) => route });
  assert.equal(await api.load('requestsMore', 'pc_a+b'), '/requests?cursor=pc_a%2Bb');
});

test('an invalidated cursor offers a reload instead of more rows', async () => {
  const source = pagedSource(async () => {
    throw new ApiError(400, { code: 'INVALID_CURSOR', category: 'input', retryable: false, message: '游标已失效。' });
  });
  const html = await renderSettled(createStore(source), 'requests', uiState({ page: 'requests', reqMore: ['pc_first'] }));
  assert.match(html, /列表在翻页期间有变化/);
  assert.match(html, /data-act="reqReload"/);
  // The first page refreshed since: rows loaded from the older chain stay, with a note.
  const older = pagedSource(async (cursor, first) => ({ ...structuredClone(first), data: { ...first.data, next_cursor: null } }));
  const stale = await renderSettled(createStore(older), 'requests', uiState({ page: 'requests', reqMore: ['pc_older'] }));
  assert.match(stale, /列表开头已刷新/);
  assert.match(stale, /data-act="reqReload"/);
});

test('partial request details do not turn unobserved approvals or events into absence', async () => {
  const fixtures = structuredClone(FIXTURES);
  const item = fixtures['requests/running.json'].data.items[0];
  const detail = Object.values(fixtures).find((f) => f.data?.summary?.request_id === item.request_id);
  assert.ok(detail);
  detail.data.approvals = [];
  detail.data.events = { available_from_seq: 0, next_seq: 0, has_more: false };
  detail.warnings.push({ code: 'REQUEST_HISTORY_PARTIAL', message: '仅显示历史概要。', field: null });
  const html = await renderSettled(createStore(createFixtureSource(fixtures, 'running')), 'requests',
    uiState({ page: 'requests', req: item.request_id, reqTab: 'approvals' }));
  assert.match(html, /尚未接入这个请求的审批记录/);
  assert.match(html, /尚未接入这个请求的事件，仅显示概要/);
  assert.doesNotMatch(html, /这个请求没有审批记录/);
});

const PAYLOAD = '<img src=x onerror=alert(1)>';
const FREE_TEXT = new Set(['title', 'label', 'message', 'description', 'display', 'summary', 'note', 'explanation', 'text',
  'value', 'caller_label', 'agent_label', 'fit', 'detail', 'path', 'version', 'tunnel_id']);
function poison(node) {
  if (Array.isArray(node)) return node.map(poison);
  if (!node || typeof node !== 'object') return node;
  return Object.fromEntries(Object.entries(node).map(([k, v]) => [k, typeof v === 'string' && FREE_TEXT.has(k) ? PAYLOAD + v : poison(v)]));
}

test('text from DTOs is escaped on every page', async () => {
  const poisoned = poison(structuredClone(FIXTURES));
  for (const scenario of Object.keys(FIXTURE_SCENARIOS)) {
    for (const page of Object.keys(PAGES)) {
      const store = createStore(createFixtureSource(poisoned, scenario));
      const html = await renderSettled(store, page, uiState({ page, req: 'req_run_82f3e9c695dc6b8d1b11818d5701919e' }));
      assert.ok(!html.includes(PAYLOAD), `${scenario}/${page} rendered raw HTML from a DTO`);
    }
  }
});

// A live-shaped source: bootstrap as the read-only control plane reports it today.
function liveSource({ fail = {} } = {}) {
  const calls = [];
  const boot = structuredClone(FIXTURES['bootstrap/running.json']);
  boot.data_source = 'live';
  const off = { catalog: false, prepare: false, commit: false, reason: 'not_implemented' };
  Object.assign(boot.data.capabilities, {
    settings: { ...off }, presets: { ...off }, connection: { ...off },
    requests: { read: false, actions: { cancel: false }, reason: 'not_implemented' },
  });
  const runtime = structuredClone(FIXTURES['runtime/running.json']);
  runtime.data_source = 'live';
  return {
    calls,
    source: {
      mode: 'live',
      openEvents: null,
      async load(key, param) {
        calls.push(param ? `${key}:${param}` : key);
        if (fail[key]) throw fail[key];
        if (key === 'bootstrap') return structuredClone(boot);
        if (key === 'runtime') return structuredClone(runtime);
        throw new ApiError(404, { code: 'UNKNOWN_ROUTE', category: 'input', retryable: false, message: '接口不存在。' });
      },
    },
  };
}

// A first run has no service up yet; a running one keeps its workbench.
function firstRun(key, envelope) {
  const facts = key === 'bootstrap' ? envelope.data.runtime : key === 'runtime' ? envelope.data : null;
  if (facts) facts.service = { ...facts.service, state: 'stopped', reason_code: null };
  return envelope;
}

test('gated resources are never requested and show the capability reason', async () => {
  const { source, calls } = liveSource();
  for (const page of ['connect', 'presets', 'requests', 'settings']) {
    const html = await renderSettled(createStore(source), page, uiState({ page }));
    assert.match(html, /暂不可用/, page);
    assert.match(html, /not_implemented/, page);
  }
  assert.deepEqual([...new Set(calls)].sort(), ['bootstrap', 'runtime']);
});

test('dashboard and environment gates prevent unavailable live routes', async () => {
  const first = liveSource();
  const original = first.source.load;
  first.source.load = async (key, param) => {
    const envelope = await original(key, param);
    if (key === 'bootstrap') {
      envelope.data.capabilities.dashboard = { read: false, actions: {}, reason: 'not_implemented' };
    }
    return envelope;
  };
  const home = await renderSettled(createStore(first.source), 'home', uiState({ page: 'home' }));
  assert.match(home, /not_implemented/);
  assert.ok(!first.calls.includes('dashboard'));

  const second = liveSource();
  const originalSecond = second.source.load;
  second.source.load = async (key, param) => {
    const envelope = await originalSecond(key, param);
    if (key === 'bootstrap') {
      envelope.data.instance.setup_completed = false;
      envelope.data.capabilities.environment = { read: false, actions: {}, reason: 'not_implemented' };
    }
    return firstRun(key, envelope);
  };
  const setup = await renderSettled(createStore(second.source), 'home', uiState({ page: 'home' }));
  assert.match(setup, /not_implemented/);
  assert.ok(!second.calls.includes('environment'));
});

test('live environment checks render probe reasons and say candidates are not searched', async () => {
  const { source, calls } = liveSource();
  const original = source.load;
  source.load = async (key, param) => {
    if (key === 'environment') {
      calls.push(key);
      const env = structuredClone(FIXTURES['environment/windows.json']);
      env.data_source = 'live';
      env.warnings = env.warnings.filter((w) => w.code !== 'FIXTURE_DATA');
      Object.assign(env.data.checks[2], { state: 'unknown', version: null, reason_code: 'probe_timeout' });
      env.data.workspace_candidates = [];
      env.data.tunnel_client_candidates = [];
      return env;
    }
    const envelope = await original(key, param);
    if (key === 'bootstrap') envelope.data.instance.setup_completed = false;
    return firstRun(key, envelope);
  };
  const html = await renderSettled(createStore(source), 'home', uiState({ page: 'home' }));
  assert.ok(calls.includes('environment'));
  assert.match(html, /版本探测超时/);
  assert.equal(html.match(/控制面目前不自动搜索磁盘/g).length, 2);
  assert.doesNotMatch(html, BROKEN);
});

test('a failed live read shows the real error and never falls back to sample data', async () => {
  const { source } = liveSource();
  const html = await renderSettled(createStore(source), 'home');
  assert.match(html, /工作台汇总读取失败/);
  assert.match(html, /UNKNOWN_ROUTE/);
  assert.ok(!html.includes('让 Codex 修复失败的测试'), 'fixture request leaked into live mode');
  assert.match(html, /服务运行中/);
});

test('a page served by the control plane is always live', () => {
  const params = (q) => new URLSearchParams(q);
  assert.deepEqual(chooseMode({ hasNonce: true, params: params('source=fixture') }), { mode: 'live', ignoredFixture: true });
  assert.deepEqual(chooseMode({ hasNonce: false, params: params('source=fixture&s=fault') }), { mode: 'fixture', scenario: 'fault' });
  assert.deepEqual(chooseMode({ hasNonce: false, params: params('s=fault') }), { mode: 'none' });
  assert.equal(chooseMode({ hasNonce: false, params: params('source=fixture&s=bogus') }).scenario, 'running');
});

/* ---------------- sync decisions ---------------- */

const known = { serverRevision: 'srv_a', generation: 'gen_a' };
const poll = (rev, gen) => ({ kind: 'poll', key: 'runtime', envelope: { server_revision: rev, data: { generation: gen } } });

test('poll results resync on generation or revision change only', () => {
  assert.deepEqual(classifySignal(known, poll('srv_a', 'gen_a')), { action: 'accept' });
  assert.deepEqual(classifySignal(known, poll('srv_b', 'gen_b')), { action: 'resync', reason: 'generation_changed' });
  assert.deepEqual(classifySignal(known, poll('srv_b', 'gen_a')), { action: 'resync', reason: 'revision_changed' });
  assert.deepEqual(classifySignal(known, poll('srv_b', null)), { action: 'resync', reason: 'generation_changed' });
  assert.deepEqual(classifySignal({ serverRevision: undefined, generation: undefined }, poll('srv_b', 'gen_b')), { action: 'accept' });
});

test('events refresh what they touch and resync on gaps, restarts and config', () => {
  const event = (type, extra = {}) => ({ kind: 'event', event: { type, instance_generation: 'gen_a', ...extra } });
  assert.deepEqual(classifySignal(known, event('event_gap')), { action: 'resync', reason: 'event_gap' });
  assert.deepEqual(classifySignal(known, event('request.running', { instance_generation: 'gen_b' })), { action: 'resync', reason: 'generation_changed' });
  assert.deepEqual(classifySignal(known, event('config.committed')), { action: 'resync', reason: 'config_changed' });
  assert.deepEqual(classifySignal(known, event('request.running', { request_id: 'req_x' })),
    { action: 'refresh', keys: ['requests', 'dashboard', 'request:req_x', 'runEvents:req_x'] });
  assert.equal(classifySignal(known, event('runtime.state_changed')).action, 'refresh');
  assert.deepEqual(classifySignal(known, event('something.new')), { action: 'resync', reason: 'event_unrecognized' });
  assert.deepEqual(classifySignal(known, { kind: 'event', event: null }), { action: 'resync', reason: 'event_unreadable' });
  assert.deepEqual(classifySignal(known, { kind: 'stream_lost' }), { action: 'degraded', reason: 'events_disconnected' });
  assert.deepEqual(classifySignal(known, { kind: 'stream_restored' }), { action: 'resync', reason: 'events_reconnected' });
  assert.deepEqual(classifySignal(known, { kind: 'resumed' }), { action: 'resync', reason: 'page_resumed' });
  assert.deepEqual(classifySignal(known, { kind: 'events', events: [event('runtime.state_changed').event, event('storage.health_changed').event] }),
    { action: 'refresh', keys: ['bootstrap', 'runtime', 'dashboard', 'connection'] });
  assert.deepEqual(classifySignal(known, { kind: 'events', events: [event('tunnel.state_changed').event, event('event_gap').event] }),
    { action: 'resync', reason: 'event_gap' });
  for (const sample of FIXTURES['events/running-stream.json']) {
    const decision = classifySignal({ serverRevision: 'srv', generation: sample.instance_generation ?? 'gen' }, { kind: 'event', event: sample });
    assert.ok(['refresh', 'resync'].includes(decision.action), sample.type);
    if (sample.type === 'event_gap') assert.equal(decision.reason, 'event_gap');
  }
});

/* ---------------- store ---------------- */

test('resync drops every cached resource; a failed refresh drops stale data', async () => {
  const source = createFixtureSource(FIXTURES, 'running');
  const store = createStore(source);
  store.ensure('bootstrap');
  await tick();
  store.ensure('dashboard');
  await tick();
  assert.equal(store.entry('dashboard').status, 'ready');
  store.resync('generation_changed');
  assert.equal(store.entry('dashboard').status, 'idle');
  assert.equal(store.entry('bootstrap').status, 'idle');
  assert.equal(store.known.generation, undefined);
  assert.equal(store.sync.resync.reason, 'generation_changed');

  store.ensure('bootstrap');
  await tick();
  store.ensure('dashboard');
  await tick();
  source.load = async () => { throw new ApiError(503, { code: 'RUNTIME_UNKNOWN', category: 'lifecycle', retryable: true, message: 'x' }); };
  store.signal({ kind: 'event', event: { type: 'storage.health_changed', instance_generation: store.known.generation } });
  await tick();
  assert.equal(store.entry('dashboard').status, 'error');
  assert.equal(store.entry('dashboard').data, undefined);
});

test('polling notices a restarted service and a recovered connection', async () => {
  const { source } = liveSource();
  const store = createStore(source);
  store.ensure('bootstrap');
  await tick();
  let fire;
  const timers = { setInterval: (fn) => { fire = fn; return 1; }, clearInterval: () => {} };
  const stop = startSync(store, { timers, doc: null });
  assert.equal(store.sync.state, 'polling');

  fire();
  await tick();
  assert.equal(store.sync.resync.count, 0);

  const original = source.load;
  source.load = async () => { throw new ApiError(0, { code: 'UI_NETWORK', category: 'internal', retryable: true, message: 'x' }); };
  fire();
  await tick();
  assert.equal(store.sync.state, 'degraded');
  assert.equal(store.sync.reason, 'poll_failed');
  const lastOk = store.sync.lastOkAt;
  assert.ok(lastOk);
  source.load = original;
  fire();
  await tick();
  assert.equal(store.sync.resync.reason, 'connection_restored');
  assert.equal(store.sync.state, 'polling');
  assert.equal(store.sync.reason, null);

  store.ensure('bootstrap');
  await tick();
  source.load = async (key) => {
    const env = await original(key);
    env.data.generation = 'gen_ffffffffffffffffffffffffffffffff';
    return env;
  };
  fire();
  await tick();
  assert.equal(store.sync.resync.reason, 'generation_changed');
  stop();
});

test('a tunnel change inside one generation reaches the topology and the dashboard', async () => {
  const fixtures = structuredClone(FIXTURES);
  const inner = createFixtureSource(fixtures, 'unobserved');
  const tunnelFact = (envelope, state, reason) => Object.assign(envelope.data.tunnel, { state, reason_code: reason });
  const calls = [];
  let down = false;
  const source = {
    mode: 'live',
    openEvents: null,
    async load(key, param) {
      calls.push(key);
      const envelope = await inner.load(key, param);
      if (key === 'runtime' && down) tunnelFact(envelope, 'failed', 'tunnel_not_ready');
      if (key === 'connection' && down) {
        Object.assign(envelope.data.nodes.find((n) => n.node_id === 'tunnel'), { state: 'failed', reason_code: 'tunnel_not_ready' });
        envelope.data.edges.find((e) => e.from_node === 'tunnel').state = 'failed';
      }
      return envelope;
    },
  };
  const store = createStore(source);
  const ui = uiState({ page: 'connect', topoSel: 'tunnel' });
  await renderSettled(store, 'home', ui);
  const before = await renderSettled(store, 'connect', ui);
  assert.match(before.split('node-detail')[1], /已验证/);
  let fire;
  const stop = startSync(store, { timers: { setInterval: (fn) => { fire = fn; return 1; }, clearInterval: () => {} }, doc: null });

  // Nothing changed: the connection is re-read, the dashboard is left alone.
  calls.length = 0;
  fire();
  await tick();
  await tick();
  assert.deepEqual(calls.sort(), ['connection', 'runtime']);

  down = true;
  calls.length = 0;
  fire();
  await tick();
  await tick();
  assert.equal(store.sync.resync.count, 0);
  assert.deepEqual(calls.sort(), ['connection', 'dashboard', 'runtime']);
  const after = await renderSettled(store, 'connect', ui);
  assert.doesNotMatch(after.split('node-detail')[1], /已验证/);
  assert.match(after.split('node-detail')[1], /失败/);
  stop();
});

function eventSource(overrides = {}) {
  const source = createFixtureSource(FIXTURES, 'running');
  const calls = [];
  const live = { ...source, mode: 'live', openEvents: async (h) => { live.handlers = h; return () => {}; } };
  live.load = async (key, param) => { calls.push(key); return (overrides[key] || source.load)(key, param); };
  return { live, calls };
}
const fakeTimers = () => {
  const t = { queued: [], intervals: [] };
  Object.assign(t, {
    setTimeout: (fn) => { t.queued.push(fn); return t.queued.length; }, clearTimeout: () => {},
    setInterval: (fn) => { t.intervals.push(fn); return fn; },
    clearInterval: (fn) => { t.intervals = t.intervals.filter((f) => f !== fn); },
    flush: () => { const fns = t.queued; t.queued = []; fns.forEach((fn) => fn()); },
  });
  return t;
};

test('the event stream catches up once on open, merges a burst and resyncs on gaps', async () => {
  const { live, calls } = eventSource();
  const store = createStore(live);
  store.ensure('bootstrap');
  await tick();
  store.ensure('dashboard');
  await tick();
  const timers = fakeTimers();
  startSync(store, { doc: null, timers });
  await tick();
  assert.equal(store.sync.state, 'events');

  calls.length = 0;
  live.handlers.onOpen();
  await tick();
  await tick();
  assert.ok(calls.includes('runtime'));
  assert.ok(calls.includes('dashboard')); // loaded request views are re-read too, before any hint
  assert.equal(store.sync.resync.count, 0);

  calls.length = 0;
  const gen = store.known.generation;
  for (const type of ['runtime.state_changed', 'tunnel.state_changed', 'storage.health_changed']) {
    live.handlers.onEvent({ type, instance_generation: gen });
  }
  assert.equal(timers.queued.length, 1);
  assert.deepEqual(calls, []);
  timers.flush();
  await tick();
  assert.deepEqual(calls.filter((k) => k === 'dashboard'), ['dashboard']);
  assert.equal(store.sync.resync.count, 0);

  live.handlers.onLost(false);
  assert.equal(store.sync.state, 'degraded');
  live.handlers.onOpen();
  assert.equal(store.sync.resync.reason, 'events_reconnected');
  store.ensure('bootstrap');
  await tick();
  live.handlers.onEvent({ type: 'runtime.health_changed', instance_generation: store.known.generation });
  live.handlers.onEvent({ type: 'event_gap', instance_generation: store.known.generation });
  timers.flush();
  assert.equal(store.sync.resync.reason, 'event_gap');
  live.handlers.onEvent({ type: 'config.revision_changed', instance_generation: store.known.generation });
  timers.flush();
  assert.equal(store.sync.resync.reason, 'config_changed');
});

async function syncing() {
  const { live, calls } = eventSource();
  const store = createStore(live);
  store.ensure('bootstrap');
  await tick();
  const timers = fakeTimers();
  const stop = startSync(store, { doc: null, timers });
  await tick();
  return { live, calls, store, timers, stop };
}
const apiError = (status, code) => new ApiError(status, { code, category: 'security', retryable: false, message: 'x' });

test('a stream the browser closed polls at once: a lost session stops it, anything else recovers', async () => {
  const lost = await syncing();
  lost.live.load = async () => { throw apiError(401, 'NONCE_INVALID'); };
  lost.live.handlers.onLost(true);
  await tick();
  await tick();
  assert.equal(lost.store.sync.state, 'degraded');
  assert.equal(lost.store.sync.error.code, 'NONCE_INVALID');
  assert.equal(lost.timers.intervals.length, 0);

  const busy = await syncing();
  const load = busy.live.load;
  busy.live.load = async () => { throw apiError(429, 'RATE_LIMITED'); };
  busy.live.handlers.onLost(true);
  await tick();
  await tick();
  assert.equal(busy.store.sync.state, 'degraded');
  assert.equal(busy.timers.intervals.length, 1);
  busy.live.load = load;
  busy.timers.intervals[0]();
  await tick();
  await tick();
  assert.equal(busy.store.sync.state, 'polling');
  assert.equal(busy.store.sync.resync.reason, 'connection_restored');
  busy.stop();
  assert.equal(busy.timers.intervals.length, 0);
});

test('nothing signals or polls after stop, even when a read or the stream open lands late', async () => {
  const late = await syncing();
  let finish;
  late.live.load = () => new Promise((resolve) => { finish = resolve; });
  late.live.handlers.onLost(true);
  const state = late.store.sync.state;
  late.stop();
  finish(await createFixtureSource(FIXTURES, 'running').load('runtime'));
  await tick();
  await tick();
  assert.equal(late.timers.intervals.length, 0);
  assert.equal(late.store.sync.state, state);
  late.live.handlers.onOpen();
  late.live.handlers.onEvent({ type: 'runtime.state_changed' });
  assert.equal(late.timers.queued.length, 0);

  const { live } = eventSource();
  let closes = 0;
  let opened;
  live.openEvents = () => new Promise((resolve) => { opened = resolve; });
  const store = createStore(live);
  store.ensure('bootstrap');
  await tick();
  const stop = startSync(store, { doc: null, timers: fakeTimers() });
  stop();
  opened(() => { closes += 1; });
  await tick();
  assert.equal(closes, 1);
});

/* ---------------- client ---------------- */

const envelope = (data, errors = []) => ({ schema_version: 1, data, errors, warnings: [], server_revision: null });
const respond = (status, body) => ({ status, ok: status < 400, json: async () => body });

test('the client handshakes once and re-establishes an expired session once', async () => {
  const seen = [];
  let expired = true;
  const fetchImpl = async (url, init) => {
    seen.push(`${init.method || 'GET'} ${url} ${init.headers['X-TianCheng-UI-Nonce'] ? 'nonce' : ''}`.trim());
    if (url.endsWith('/session')) return respond(200, envelope({}));
    if (expired) { expired = false; return respond(401, envelope(null, [{ code: 'SESSION_EXPIRED', category: 'security', retryable: true, message: 'x' }])); }
    return respond(200, envelope({ ok: true }));
  };
  const client = createClient({ nonce: 'n', fetchImpl });
  assert.deepEqual((await client.get('/runtime')).data, { ok: true });
  await client.get('/runtime');
  assert.deepEqual(seen, ['POST /api/v1/session nonce', 'GET /api/v1/runtime', 'POST /api/v1/session nonce', 'GET /api/v1/runtime', 'GET /api/v1/runtime']);
  assert.ok(seen.every((line) => !line.includes('?')), 'nonce or token leaked into a URL');
});

test('envelope errors, schema mismatch and network failure all surface as ApiError', async () => {
  await assert.rejects(parseEnvelope(respond(404, envelope(null, [{ code: 'UNKNOWN_ROUTE', category: 'input', retryable: false, message: 'x' }]))),
    (e) => e instanceof ApiError && e.code === 'UNKNOWN_ROUTE' && e.status === 404);
  await assert.rejects(parseEnvelope(respond(200, { ...envelope({}), schema_version: 2 })), (e) => e.code === 'UI_SCHEMA_MISMATCH');
  await assert.rejects(parseEnvelope({ status: 502, ok: false, json: async () => { throw new SyntaxError('x'); } }), (e) => e.code === 'UI_INVALID_RESPONSE');
  const client = createClient({ nonce: 'n', fetchImpl: async () => { throw new TypeError('offline'); } });
  await assert.rejects(client.get('/runtime'), (e) => e.code === 'UI_NETWORK');
  const api = createApiSource({ get: async (route) => route });
  assert.equal(await api.load('runEvents', 'req_x'), '/requests/req_x/events?after_seq=0');
});

// The live settings catalogue: no running value, no last known value, proxies redacted, per-item file errors.
test('live settings show unknown running values, redaction and item errors without sample history', async () => {
  const { source, calls } = liveSource();
  const load = source.load;
  const settings = structuredClone(FIXTURES['settings-catalog/stopped.json']);
  settings.data_source = 'live';
  for (const item of settings.data.settings) {
    Object.assign(item, { active_value: null, last_known_active_value: null, value_state: 'runtime_unknown', platforms: ['windows'] });
  }
  const proxy = settings.data.settings.find((s) => s.id === 'connection.proxy.https');
  proxy.reset_target = { value: null, display: '未设置' };
  const preset = settings.data.settings.find((s) => s.id === 'execution.command_policy.preset');
  Object.assign(preset, {
    configured_value: { value: null, display: '读取失败' }, next_start_value: { value: null, display: '读取失败' },
    validation_errors: [{ code: 'command_policy_unreadable', message: '命令策略文件无法读取，或选择的预设不存在。' }],
  });
  source.load = async (key, param) => {
    if (key === 'bootstrap') {
      const boot = await load(key, param);
      boot.data.capabilities.settings = { catalog: true, prepare: false, commit: false, reason: 'read_only_phase' };
      return boot;
    }
    if (key === 'settings') { calls.push(key); return structuredClone(settings); }
    return load(key, param);
  };
  const store = createStore(source);
  const proxyHtml = await renderSettled(store, 'settings', uiState({ page: 'settings', setSel: 'connection.proxy.https' }));
  assert.match(proxyHtml, /读不到运行中的值/);
  assert.match(proxyHtml, /这一项的值已脱敏/);
  assert.doesNotMatch(proxyHtml, /最近一次已知/);
  assert.match(proxyHtml, /windows/);
  const presetHtml = await renderSettled(store, 'settings', uiState({ page: 'settings', setSel: preset.id }));
  assert.match(presetHtml, /command_policy_unreadable/);
  assert.match(presetHtml, /读取失败/);
  assert.ok(calls.includes('settings'));
});
