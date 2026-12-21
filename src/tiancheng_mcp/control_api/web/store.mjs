// Snapshot cache for the pages. Every resource is loaded through the source,
// tracked as idle / loading / refreshing / ready / error / unavailable, and
// dropped on resync so stale data is never presented as current.

import { ApiError } from './api.mjs';
import { gateReason } from './sources.mjs';
import { classifySignal, runtimeFactsChanged } from './sync.mjs';

const asApiError = (error) => (error instanceof ApiError ? error
  : new ApiError(0, { code: 'UI_INVALID_RESPONSE', category: 'internal', retryable: true, message: '页面处理响应时出错。' }));

export function createStore(source, { onChange = () => {}, now = () => Date.now() } = {}) {
  const entries = new Map();
  // Facts the live signals are compared against; undefined until first read.
  const known = { serverRevision: undefined, generation: undefined };
  // state/reason describe the live channel now; resync records the last full
  // re-read; lastOkAt is when the snapshot was last confirmed by a read.
  const sync = { state: source.mode === 'fixture' ? 'fixture' : 'starting', reason: null,
    resync: { reason: null, at: null, count: 0 }, lastOkAt: null, error: null };
  let epoch = 0;

  const id = (key, param) => (param == null ? key : `${key}:${param}`);
  const entry = (key, param) => entries.get(id(key, param)) || { status: 'idle', key, param };

  function remember(key, envelope) {
    known.serverRevision = envelope.server_revision;
    known.generation = key === 'bootstrap' ? envelope.data.runtime.generation : envelope.data.generation;
  }

  function accept(key, param, envelope) {
    entries.set(id(key, param), { status: 'ready', key, param, envelope, data: envelope.data, error: null });
    if (key === 'bootstrap' || key === 'runtime') {
      remember(key, envelope);
      sync.lastOkAt = now();
    }
  }

  // Starts a load; the caller is mid-render, so the change is announced only
  // when the response settles.
  async function load(key, param) {
    const token = epoch;
    const previous = entry(key, param);
    entries.set(id(key, param), { ...previous, status: previous.status === 'ready' ? 'refreshing' : 'loading' });
    try {
      const envelope = await source.load(key, param);
      if (token !== epoch) return;
      accept(key, param, envelope);
    } catch (error) {
      if (token !== epoch) return;
      // A failed refresh drops the old data instead of showing it as current.
      entries.set(id(key, param), { status: 'error', key, param, error: asApiError(error) });
    }
    onChange();
  }

  // What a page should show for a resource right now; starts loading on demand.
  function ensure(key, param) {
    if (key !== 'bootstrap') {
      const boot = entry('bootstrap');
      if (boot.status !== 'ready' && boot.status !== 'refreshing') {
        if (boot.status === 'idle') load('bootstrap');
        return { status: boot.status === 'error' ? 'blocked' : 'loading', key, param };
      }
      const reason = gateReason(key, boot.data.capabilities);
      if (reason) return { status: 'unavailable', reason, key, param };
    }
    if (entry(key, param).status === 'idle') load(key, param);
    return entry(key, param);
  }

  function refresh(keys) {
    for (const [, current] of entries) {
      if (keys.includes(id(current.key, current.param)) || keys.includes(current.key)) load(current.key, current.param);
    }
  }

  // Drop every cached read of a resource, so the next ensure reads it afresh.
  function forget(key) {
    for (const [name, current] of entries) if (current.key === key) entries.delete(name);
  }

  function resync(reason) {
    epoch += 1;
    entries.clear();
    // Compare later signals with the fresh snapshot, not the discarded one.
    known.serverRevision = undefined;
    known.generation = undefined;
    sync.resync = { reason, at: now(), count: sync.resync.count + 1 };
    onChange();
  }

  function setSync(state, reason = null) {
    Object.assign(sync, { state, reason });
    onChange();
  }

  // Apply a live signal (poll result, server event, stream loss, page resume).
  function signal(input) {
    const decision = classifySignal(known, input);
    if (decision.action === 'resync') return resync(decision.reason);
    if (decision.action === 'degraded') {
      sync.error = input.error || null;
      return setSync('degraded', decision.reason);
    }
    if (decision.action === 'accept') {
      const wasDegraded = sync.state === 'degraded';
      const before = entry(input.key).data;
      accept(input.key, null, input.envelope);
      Object.assign(sync, { state: input.mode, reason: null, error: null });
      if (wasDegraded) return resync('connection_restored');
      // Connection also reports secrets and paths outside the revision, and is
      // cheap to read; the dashboard only follows the runtime facts.
      refresh(runtimeFactsChanged(input.key, before, input.envelope.data) ? ['connection', 'dashboard'] : ['connection']);
      return onChange();
    }
    if (decision.action === 'refresh') {
      sync.state = 'events';
      return refresh(decision.keys);
    }
    return undefined;
  }

  return { source, sync, known, ensure, entry, refresh, forget, resync, setSync, signal };
}
