// Network access for the control plane. The only module that calls fetch or
// opens an EventSource; pages and the store go through sources.mjs.

export const API_BASE = '/api/v1';
export const SCHEMA_VERSION = 1;
const NONCE_HEADER = 'X-TianCheng-UI-Nonce';

// Error codes the page raises itself; everything else comes from the server
// envelope and is one of contract.ERROR_CODES.
export const CLIENT_ERRORS = {
  UI_NETWORK: ['internal', true, '连不上本机控制面，服务可能已退出。'],
  UI_INVALID_RESPONSE: ['internal', true, '控制面返回了无法解析的响应。'],
  UI_SCHEMA_MISMATCH: ['input', false, '页面与控制面的接口版本不一致，请刷新页面。'],
  UI_FIXTURE_MISSING: ['input', false, '样例数据里没有这一项。'],
};

export class ApiError extends Error {
  constructor(status, item) {
    super(item.message);
    this.name = 'ApiError';
    this.status = status;
    this.code = item.code;
    this.category = item.category;
    this.retryable = Boolean(item.retryable);
    this.details = item.details || {};
    this.retryAfterMs = item.retry_after_ms ?? null;
  }
}

export function clientError(code, status = 0) {
  const [category, retryable, message] = CLIENT_ERRORS[code];
  return new ApiError(status, { code, category, retryable, message });
}

// Turn a fetch Response into an envelope, or throw the envelope's first error.
export async function parseEnvelope(response) {
  let body;
  try {
    body = await response.json();
  } catch {
    throw clientError('UI_INVALID_RESPONSE', response.status);
  }
  if (!body || typeof body !== 'object' || !Array.isArray(body.errors)) throw clientError('UI_INVALID_RESPONSE', response.status);
  if (body.schema_version !== SCHEMA_VERSION) throw clientError('UI_SCHEMA_MISMATCH', response.status);
  if (!response.ok || body.errors.length) {
    throw body.errors.length ? new ApiError(response.status, body.errors[0]) : clientError('UI_INVALID_RESPONSE', response.status);
  }
  return body;
}

// Same-origin client: one nonce handshake buys an HttpOnly session cookie; an
// expired session is re-established once with the in-memory nonce.
export function createClient({ nonce, fetchImpl = (...args) => fetch(...args) }) {
  let session = null;

  async function send(route, init) {
    try {
      return await fetchImpl(API_BASE + route, { credentials: 'same-origin', cache: 'no-store', ...init });
    } catch {
      throw clientError('UI_NETWORK');
    }
  }

  function handshake() {
    session ??= send('/session', { method: 'POST', headers: { [NONCE_HEADER]: nonce } })
      .then(parseEnvelope)
      .catch((error) => { session = null; throw error; });
    return session;
  }

  async function get(route) {
    await handshake();
    let response = await send(route, { headers: { Accept: 'application/json' } });
    if (response.status === 401) {
      session = null;
      await handshake();
      response = await send(route, { headers: { Accept: 'application/json' } });
    }
    return parseEnvelope(response);
  }

  // Server-sent events reuse the session cookie; no nonce or token in the URL.
  async function openEvents(route, { onEvent, onOpen, onLost }, EventSourceImpl = globalThis.EventSource) {
    await handshake();
    const stream = new EventSourceImpl(API_BASE + route, { withCredentials: false });
    stream.onopen = () => onOpen();
    // CLOSED (2) means the browser gave up for good, e.g. the server refused the session.
    stream.onerror = () => onLost(stream.readyState === 2);
    stream.onmessage = (message) => {
      let event;
      try { event = JSON.parse(message.data); } catch { return onLost(); }
      onEvent(event);
    };
    return () => stream.close();
  }

  return { handshake, get, openEvents };
}
