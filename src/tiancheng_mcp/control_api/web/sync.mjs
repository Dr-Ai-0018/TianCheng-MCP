// Live updates are hints, never the source of truth: an event or a poll only
// decides whether to refresh some resources or to drop everything and
// re-read the REST snapshot. Nothing here replays or retries a run.

export const POLL_INTERVAL_MS = 5000;

// Which resources an event topic can make stale.
const RUNTIME_KEYS = ['bootstrap', 'runtime', 'dashboard', 'connection'];
// Every loaded read a request hint can make stale: the list, the dashboard, each request and its events.
const REQUEST_KEYS = ['requests', 'dashboard', 'request', 'runEvents'];

function eventKeys(event) {
  const scoped = event.request_id ? [`request:${event.request_id}`, `runEvents:${event.request_id}`] : [];
  if (event.type.startsWith('runtime.') || event.type.startsWith('tunnel.')) return RUNTIME_KEYS;
  if (event.type.startsWith('request.') || event.type.startsWith('approval.')) return ['requests', 'dashboard', ...scoped];
  if (event.type.startsWith('storage.')) return ['dashboard'];
  return null;
}

// The Tunnel can drop and recover inside one generation and revision, so a
// poll has to compare the facts themselves to see that derived views are stale.
const RUNTIME_FACTS = ['service', 'tunnel', 'mcp_roundtrip', 'active_config'];
export function runtimeFactsChanged(key, before, after) {
  if (!before) return true;
  const [was, now] = key === 'bootstrap' ? [before.runtime, after.runtime] : [before, after];
  return RUNTIME_FACTS.some((name) => was[name].state !== now[name].state || was[name].reason_code !== now[name].reason_code);
}

// Pure decision for one signal against the facts last read from REST.
// known: { serverRevision, generation } (undefined before the first read).
export function classifySignal(known, signal) {
  switch (signal.kind) {
    case 'poll': {
      const data = signal.envelope.data;
      const generation = signal.key === 'bootstrap' ? data.runtime.generation : data.generation;
      if (known.generation !== undefined && generation !== known.generation) return { action: 'resync', reason: 'generation_changed' };
      if (known.serverRevision !== undefined && signal.envelope.server_revision !== known.serverRevision) {
        return { action: 'resync', reason: 'revision_changed' };
      }
      return { action: 'accept' };
    }
    case 'event': {
      const event = signal.event;
      if (!event || typeof event.type !== 'string') return { action: 'resync', reason: 'event_unreadable' };
      if (event.type === 'event_gap') return { action: 'resync', reason: 'event_gap' };
      if (known.generation !== undefined && event.instance_generation !== undefined
          && event.instance_generation !== known.generation) return { action: 'resync', reason: 'generation_changed' };
      if (event.type.startsWith('config.')) return { action: 'resync', reason: 'config_changed' };
      const keys = eventKeys(event);
      return keys ? { action: 'refresh', keys } : { action: 'resync', reason: 'event_unrecognized' };
    }
    case 'events': {
      // A burst of events read as one: the first resync wins, refreshes merge.
      const keys = new Set();
      for (const event of signal.events) {
        const decision = classifySignal(known, { kind: 'event', event });
        if (decision.action !== 'refresh') return decision;
        decision.keys.forEach((key) => keys.add(key));
      }
      return keys.size ? { action: 'refresh', keys: [...keys] } : { action: 'none' };
    }
    case 'stream_lost': return { action: 'degraded', reason: 'events_disconnected' };
    case 'stream_restored': return { action: 'resync', reason: 'events_reconnected' };
    case 'poll_failed': return { action: 'degraded', reason: 'poll_failed' };
    case 'resumed': return { action: 'resync', reason: 'page_resumed' };
    default: return { action: 'none' };
  }
}

export const EVENT_BATCH_MS = 250;

// Errors only reopening the page cures; polling on would just repeat them.
export const REOPEN_CODES = ['NONCE_INVALID', 'SESSION_REQUIRED', 'SESSION_EXPIRED', 'ORIGIN_REJECTED'];

// Start watching the live source once bootstrap is ready. Uses the event
// stream when the server offers one, otherwise polls runtime (or bootstrap
// when runtime is not readable). A stream the browser closed for good falls
// back to polling at once, which stops only on an error that needs the page
// reopened. Returns a stop function; nothing signals after it ran.
export function startSync(store, { timers = globalThis, doc = globalThis.document, intervalMs = POLL_INTERVAL_MS,
  batchMs = EVENT_BATCH_MS } = {}) {
  const source = store.source;
  if (source.mode === 'fixture') return () => {};
  const boot = store.entry('bootstrap').data;
  const stops = [];
  let stopped = false;
  const signal = (input) => { if (!stopped) store.signal(input); };
  const pollKey = boot.capabilities.runtime.read ? 'runtime' : 'bootstrap';
  // Resolves false when polling should stop: the page has to be reopened.
  const pollOnce = (mode) => source.load(pollKey).then(
    (envelope) => { signal({ kind: 'poll', key: pollKey, envelope, mode }); return true; },
    (error) => { signal({ kind: 'poll_failed', error }); return !REOPEN_CODES.includes(error && error.code); },
  );

  let polling = null;
  const stopPolling = () => { if (polling !== null) { timers.clearInterval(polling); polling = null; } };
  stops.push(stopPolling);
  // After a lost stream the sync stays degraded until a poll succeeds, which
  // then resyncs everything; the first poll goes out at once.
  function startPolling({ recovering = false } = {}) {
    if (stopped || polling !== null) return;
    if (!recovering) store.setSync('polling');
    let inFlight = false;
    const tick = () => {
      if (stopped || inFlight || (doc && doc.visibilityState === 'hidden')) return;
      inFlight = true;
      pollOnce('polling').then((goOn) => { if (!goOn) stopPolling(); }).finally(() => { inFlight = false; });
    };
    polling = timers.setInterval(tick, intervalMs);
    if (recovering) tick();
  }

  if (boot.ui.sse_supported && source.openEvents) {
    let lost = false;
    let opened = false;
    let pending = [];
    let flush = null;
    store.setSync('events');
    const onEvent = (event) => {
      if (stopped) return;
      pending.push(event);
      if (flush === null) {
        flush = timers.setTimeout(() => {
          const events = pending;
          pending = [];
          flush = null;
          signal({ kind: 'events', events });
        }, batchMs);
      }
    };
    const onOpen = () => {
      // The first open catches what changed between the REST reads and the
      // stream: runtime by a poll, requests by re-reading whatever is loaded.
      if (!opened) {
        opened = true;
        pollOnce('events');
        store.refresh(REQUEST_KEYS);
        return;
      }
      if (lost) { lost = false; signal({ kind: 'stream_restored' }); }
    };
    const onLost = (closed) => {
      if (stopped) return;
      lost = true;
      signal({ kind: 'stream_lost' });
      // The browser reconnects by itself unless it closed the stream for good;
      // it hides why, so polling finds out: a session error stops it, anything else recovers.
      if (closed) startPolling({ recovering: true });
    };
    const opening = source.openEvents({ onEvent, onOpen, onLost });
    opening.then((close) => { if (stopped) close(); else stops.push(close); }, () => onLost(true));
    stops.push(() => { if (flush !== null) timers.clearTimeout(flush); });
  } else {
    startPolling();
  }

  if (doc) {
    const onVisible = () => { if (doc.visibilityState === 'visible') signal({ kind: 'resumed' }); };
    doc.addEventListener('visibilitychange', onVisible);
    stops.push(() => doc.removeEventListener('visibilitychange', onVisible));
  }
  return () => { stopped = true; stops.forEach((stop) => stop()); };
}
