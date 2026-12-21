// Data sources behind one interface: the live control plane or the frozen
// API v1 fixtures. Both return the same envelopes, so pages never know which
// one they are reading; the only difference is Envelope.data_source.

import { ApiError, clientError } from './api.mjs';

// Resource key -> route and the bootstrap capability that must allow reading
// it. A gated resource is never requested while its capability says no; the
// page shows the capability reason instead.
export const RESOURCES = {
  bootstrap: { route: () => '/bootstrap' },
  runtime: { route: () => '/runtime', gate: (c) => [c.runtime.read, c.runtime.reason] },
  dashboard: { route: () => '/dashboard', gate: (c) => [c.dashboard.read, c.dashboard.reason] },
  environment: { route: () => '/environment', gate: (c) => [c.environment.read, c.environment.reason] },
  connection: { route: () => '/connection', gate: (c) => [c.connection.catalog, c.connection.reason] },
  presets: { route: () => '/presets', gate: (c) => [c.presets.catalog, c.presets.reason] },
  settings: { route: () => '/settings/catalog', gate: (c) => [c.settings.catalog, c.settings.reason] },
  requests: { route: () => '/requests', gate: (c) => [c.requests.read, c.requests.reason] },
  // One later page of the list, read with the previous page's next_cursor.
  requestsMore: { route: (cursor) => `/requests?cursor=${encodeURIComponent(cursor)}`, gate: (c) => [c.requests.read, c.requests.reason] },
  request: { route: (id) => `/requests/${encodeURIComponent(id)}`, gate: (c) => [c.requests.read, c.requests.reason] },
  launches: { route: () => '/launches', gate: (c) => [c.requests.read, c.requests.reason] },
  launch: { route: (id) => `/launches/${encodeURIComponent(id)}`, gate: (c) => [c.requests.read, c.requests.reason] },
  runEvents: { route: (id) => `/requests/${encodeURIComponent(id)}/events?after_seq=0`, gate: (c) => [c.requests.read, c.requests.reason] },
};

// null when the resource may be read, otherwise the capability reason code.
export function gateReason(key, capabilities) {
  const gate = RESOURCES[key].gate;
  if (!gate) return null;
  const [allowed, reason] = gate(capabilities);
  return allowed ? null : (reason || 'not_implemented');
}

export function createApiSource(client) {
  return {
    mode: 'live',
    load: (key, param) => client.get(RESOURCES[key].route(param)),
    openEvents: (handlers) => client.openEvents('/events', handlers),
  };
}

// Which fixture file stands for each resource in each sample scenario. The
// fault scenario has no catalogue fixtures of its own: the service is still
// running there, so it reads the running catalogue, presets and requests.
// Resources missing from a scenario fail with UI_FIXTURE_MISSING instead of
// borrowing an unrelated file. The unobserved scenario is what the control
// plane can read today: values it cannot observe are null with a reason, so it
// carries no settings, request list or verified MCP service that would
// contradict those nulls.
export const FIXTURE_SCENARIOS = {
  // Preset definitions and the settings catalogue do not depend on setup.
  firstrun: {
    bootstrap: 'bootstrap/firstrun.json', runtime: 'runtime/firstrun.json', dashboard: 'dashboard/firstrun.json',
    connection: 'connection/firstrun.json', presets: 'presets/stopped.json',
    settings: 'settings-catalog/stopped.json', requests: 'requests/firstrun.json',
  },
  stopped: {
    bootstrap: 'bootstrap/stopped.json', runtime: 'runtime/stopped.json', dashboard: 'dashboard/stopped.json',
    connection: 'connection/stopped.json', presets: 'presets/stopped.json',
    settings: 'settings-catalog/stopped.json', requests: 'requests/stopped.json',
  },
  running: {
    bootstrap: 'bootstrap/running.json', runtime: 'runtime/running.json', dashboard: 'dashboard/running.json',
    connection: 'connection/running.json', presets: 'presets/running.json',
    settings: 'settings-catalog/running.json', requests: 'requests/running.json', launches: 'launches/running.json',
  },
  fault: {
    bootstrap: 'bootstrap/fault.json', runtime: 'runtime/fault.json', dashboard: 'dashboard/fault.json',
    connection: 'connection/fault.json', presets: 'presets/running.json',
    settings: 'settings-catalog/running.json', requests: 'requests/running.json', launches: 'launches/running.json',
  },
  unobserved: {
    bootstrap: 'bootstrap/unobserved.json', runtime: 'runtime/unobserved.json', dashboard: 'dashboard/unobserved.json',
    connection: 'connection/unobserved.json',
    presets: 'presets/unobserved.json',
  },
};
export const FIXTURE_SCENARIO_LABELS = [
  ['firstrun', '首次运行'], ['stopped', '已停止'], ['running', '运行中'], ['fault', '故障'], ['unobserved', '部分未知'],
];

export function createFixtureSource(fixtures, scenario) {
  const files = FIXTURE_SCENARIOS[scenario];
  if (!files) throw new Error(`unknown fixture scenario ${scenario}`);
  const copy = (file) => {
    const envelope = fixtures[file];
    if (!envelope) throw clientError('UI_FIXTURE_MISSING', 404);
    if (envelope.errors.length) throw new ApiError(404, envelope.errors[0]);
    return structuredClone(envelope);
  };
  const byRequest = (prefix, pick) => Object.keys(fixtures).find((file) => file.startsWith(prefix) && pick(fixtures[file].data));

  async function load(key, param) {
    if (key === 'environment') {
      const platform = fixtures[files.bootstrap].data.instance.platform;
      return copy(`environment/${platform}.json`);
    }
    if (key === 'request') return copy(byRequest('request-detail/', (d) => d.summary.request_id === param));
    if (key === 'runEvents') return copy(byRequest('run-events/', (d) => d.request_id === param));
    if (key === 'launch') return copy(byRequest('launch-detail/', (d) => d.launch.launch_id === param));
    return copy(files[key]);
  }

  return { mode: 'fixture', scenario, load, openEvents: null };
}
