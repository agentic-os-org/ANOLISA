const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');
const babel = require('@babel/core');

function transpile(relativePath) {
  const out = babel.transformFileSync(join(process.cwd(), relativePath), {
    presets: [
      ['@babel/preset-env', { targets: { node: 'current' } }],
      ['@babel/preset-typescript', { isTSX: true, allExtensions: true }],
      ['@babel/preset-react', { runtime: 'classic' }],
    ],
  });
  return out.code;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

function createHooksDriver() {
  const slots = [];
  const driver = {
    slots,
    _memos: [],
    _callbackCache: [],
    render(Component, props = {}) {
      driver._cursor = 0;
      driver._memoIndex = 0;
      driver._callbackIndex = 0;
      driver._effects = [];
      driver._callbacks = [];
      const element = Component(props);
      return { element, effects: driver._effects, callbacks: driver._callbacks };
    },
    useState(initial) {
      const slot = slots[driver._cursor] ?? {
        value: typeof initial === 'function' ? initial() : initial,
      };
      slots[driver._cursor] = slot;
      if (!slot.setter) {
        slot.setter = (update) => {
          slot.value = typeof update === 'function' ? update(slot.value) : update;
        };
      }
      driver._cursor += 1;
      return [slot.value, slot.setter];
    },
    useRef(initial) {
      const slot = slots[driver._cursor] ?? { value: { current: initial } };
      slots[driver._cursor] = slot;
      driver._cursor += 1;
      return slot.value;
    },
    useEffect(fn, deps) {
      fn.__deps = Array.isArray(deps) ? deps : [];
      driver._effects.push(fn);
    },
    useCallback(fn, deps) {
      const index = driver._callbackIndex;
      driver._callbackIndex += 1;
      const depList = Array.isArray(deps) ? deps : [];
      const cached = driver._callbackCache[index];
      const stable = cached
        && cached.deps.length === depList.length
        && cached.deps.every((dep, i) => Object.is(dep, depList[i]));
      if (!stable) driver._callbackCache[index] = { fn, deps: depList };
      const value = stable ? cached.fn : fn;
      driver._callbacks.push(value);
      return value;
    },
    useMemo(factory, deps) {
      const index = driver._memoIndex;
      driver._memoIndex += 1;
      const depList = Array.isArray(deps) ? deps : [];
      const cached = driver._memos[index];
      if (cached
          && cached.deps.length === depList.length
          && cached.deps.every((dep, i) => Object.is(dep, depList[i]))) {
        return cached.value;
      }
      const value = factory();
      driver._memos[index] = { value, deps: depList };
      return value;
    },
  };
  return driver;
}

function loadModule(relativePath, moduleStubs = {}, driver = null) {
  const code = transpile(relativePath);
  const module = { exports: {} };
  const hooks = driver
    ? {
      useState: driver.useState,
      useRef: driver.useRef,
      useEffect: driver.useEffect,
      useCallback: driver.useCallback,
      useMemo: driver.useMemo,
    }
    : {};
  const reactStub = {
    __esModule: true,
    default: { createElement: (type, props, ...children) => ({ type, props, children }), ...hooks },
    createElement: (type, props, ...children) => ({ type, props, children }),
    ...hooks,
  };
  const requireStub = (name) => {
    if (name === 'react') return reactStub;
    if (moduleStubs[name]) return moduleStubs[name];
    throw new Error(`unexpected require from ${relativePath}: ${name}`);
  };
  const fn = new Function('require', 'module', 'exports', code);
  fn(requireStub, module, module.exports);
  return module.exports;
}

function deferredFetchStubs(names) {
  const calls = {};
  const stubs = {};
  for (const name of names) {
    calls[name] = [];
    stubs[name] = (...args) => {
      const d = deferred();
      calls[name].push({ args, ...d });
      return d.promise;
    };
  }
  return { calls, stubs };
}

function findElement(node, predicate) {
  if (!node || typeof node !== 'object') return null;
  if (predicate(node)) return node;
  for (const child of node.children ?? []) {
    const match = Array.isArray(child)
      ? child.map((item) => findElement(item, predicate)).find(Boolean)
      : findElement(child, predicate);
    if (match) return match;
  }
  return null;
}

function mountSecurityObservabilityPage() {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs([
    'fetchSecurityStatus',
    'fetchSecuritySummary',
    'fetchSecurityCountBy',
    'fetchSecurityEvents',
    'fetchSecurityEvent',
    'fetchSecuritySessions',
    'fetchSecurityRuns',
    'fetchSecurityTimeline',
  ]);
  const t = (key) => key;
  const stubComp = (name) => ({ [name]: () => null });
  const { SecurityObservabilityPage } = loadModule('src/pages/SecurityObservabilityPage.tsx', {
    '../components/DateTimePicker': stubComp('DateTimePicker'),
    '../utils/apiClient': stubs,
    './security/EventDetailDrawer': stubComp('EventDetailDrawer'),
    './security/EventsTab': stubComp('EventsTab'),
    './security/OverviewTab': stubComp('OverviewTab'),
    './security/TimelineTab': stubComp('TimelineTab'),
    './security/common': { StatePill: () => null, StatusPanel: () => null },
    './security/types': {
      EMPTY_EVENT_FILTERS: {},
      EVENT_PAGE_SIZE: 25,
      OVERVIEW_EVENT_SAMPLE_LIMIT: 50,
    },
    './security/utils': {
      buildObservabilityContextById: () => ({}),
      errorMessage: (err) => (err instanceof Error ? err.message : String(err)),
      mapToCountItems: () => [],
      msToNs: (ms) => ms * 1_000_000,
    },
    '../i18n': { useI18n: () => ({ t }) },
  }, driver);

  const mounted = [];
  const sameDeps = (a, b) => a.length === b.length && a.every((v, i) => Object.is(v, b[i]));

  const render = () => {
    const result = driver.render(SecurityObservabilityPage);
    result.effects.forEach((effect, index) => {
      const prev = mounted[index];
      const deps = effect.__deps;
      if (prev && sameDeps(prev.deps, deps)) return;
      prev?.cleanup?.();
      mounted[index] = { deps, cleanup: effect() };
    });
    return result;
  };

  const peek = () => driver.render(SecurityObservabilityPage);

  const unmount = () => {
    for (let i = 0; i < mounted.length; i += 1) {
      mounted[i]?.cleanup?.();
      mounted[i] = undefined;
    }
  };

  return { calls, driver, render, peek, unmount };
}

function resolveOverviewBatch(calls, batchIndex = 0, sessions = [{ session_id: 'sess-1' }]) {
  calls.fetchSecuritySummary[batchIndex].resolve({
    state: 'ok',
    data: { total_events: 5, latest_events: [{ event_id: 'sum-evt' }] },
  });
  for (let i = batchIndex * 4; i < batchIndex * 4 + 4; i += 1) {
    calls.fetchSecurityCountBy[i].resolve({
      state: 'ok',
      data: { items: [{ value: 'deny', count: 1 }] },
    });
  }
  calls.fetchSecurityEvents[batchIndex].resolve({
    state: 'ok',
    data: { items: [{ event_id: 'recent-evt' }], total: 1 },
  });
  calls.fetchSecuritySessions[batchIndex].resolve({
    state: 'ok',
    data: { items: sessions, total: sessions.length },
  });
}

test('apiClient: all eight fetchSecurity* helpers forward AbortSignal and omit undefined signal', async (t) => {
  const realFetch = global.fetch;
  t.after(() => {
    global.fetch = realFetch;
  });

  const apiClient = loadModule('src/utils/apiClient.ts', {
    '../types/optimization': {},
  });

  const recorded = [];
  global.fetch = async (url, init) => {
    recorded.push({ url, init });
    return new Response(JSON.stringify({ state: 'ok', data: { items: [] } }), { status: 200 });
  };

  const controller = new AbortController();
  await apiClient.fetchSecurityStatus(controller.signal);
  await apiClient.fetchSecuritySummary({ start_ns: 1, end_ns: 2 }, controller.signal);
  await apiClient.fetchSecurityEvents({ limit: 10 }, controller.signal);
  await apiClient.fetchSecurityEvent('evt-42', controller.signal);
  await apiClient.fetchSecurityCountBy('verdict', { start_ns: 1 }, controller.signal);
  await apiClient.fetchSecuritySessions({ limit: 20 }, controller.signal);
  await apiClient.fetchSecurityRuns('sess-9', { limit: 5 }, controller.signal);
  await apiClient.fetchSecurityTimeline({ session_id: 'sess-9', run_id: 'run-1' }, controller.signal);

  assert.equal(recorded.length, 8);
  for (const call of recorded) {
    assert.equal(call.init.credentials, 'same-origin');
    assert.equal(call.init.signal, controller.signal);
  }

  recorded.length = 0;
  await apiClient.fetchSecurityStatus();
  assert.deepEqual(recorded[0].init, { credentials: 'same-origin' });
  assert.equal('signal' in recorded[0].init, false);
});

test('security events: failed filter or page reload clears stale rows from the prior query', async () => {
  const ctx = mountSecurityObservabilityPage();
  ctx.render();
  ctx.calls.fetchSecurityStatus[0].resolve({ state: 'daemon_reachable', data: {} });
  await settle();

  ctx.render();
  resolveOverviewBatch(ctx.calls, 0);
  await settle();

  // Switch to the Events tab and populate rows for the initial filter.
  ctx.driver.slots[2].setter('events');
  ctx.render();
  assert.equal(ctx.calls.fetchSecurityEvents.length, 2);
  const firstEventsSignal = ctx.calls.fetchSecurityEvents[1].args[1];
  assert.ok(firstEventsSignal instanceof AbortSignal && !firstEventsSignal.aborted);

  ctx.calls.fetchSecurityEvents[1].resolve({
    state: 'ok',
    data: { items: [{ event_id: 'old-filter-event' }], total: 1 },
  });
  await settle();

  let eventsTab = findElement(ctx.render().element, (el) => el.type?.name === 'EventsTab');
  assert.ok(eventsTab);
  assert.deepEqual(
    eventsTab.props.events.data.items.map((item) => item.event_id),
    ['old-filter-event'],
  );

  // Start a filter reload that stays in flight, then supersede it with another filter
  // whose request fails: the in-flight request must abort and old rows must be cleared.
  ctx.driver.slots[17].setter({ verdict: 'warn' });
  ctx.driver.slots[18].setter({ verdict: 'warn' });
  ctx.render();
  assert.equal(ctx.calls.fetchSecurityEvents.length, 3);
  const inflightEventsSignal = ctx.calls.fetchSecurityEvents[2].args[1];
  assert.ok(inflightEventsSignal instanceof AbortSignal && !inflightEventsSignal.aborted);

  ctx.driver.slots[17].setter({ verdict: 'block' });
  ctx.driver.slots[18].setter({ verdict: 'block' });
  ctx.render();
  assert.equal(inflightEventsSignal.aborted, true, 'filter change must abort the prior in-flight events fetch');
  assert.equal(ctx.calls.fetchSecurityEvents.length, 4);

  ctx.calls.fetchSecurityEvents[3].reject(new Error('events backend failure'));
  await settle();

  eventsTab = findElement(ctx.render().element, (el) => el.type?.name === 'EventsTab');
  assert.equal(eventsTab.props.events, null, 'failed reload must drop stale rows from prior filter');
  assert.equal(eventsTab.props.eventsError, 'events backend failure');
  assert.equal(eventsTab.props.eventsLoading, false);
  ctx.unmount();
});

test('security sessions: failed overview sessions leg and failed loadSessions both clear stale selectedSessionId', async () => {
  const ctx = mountSecurityObservabilityPage();
  ctx.render();
  ctx.calls.fetchSecurityStatus[0].resolve({ state: 'daemon_reachable', data: {} });
  await settle();

  ctx.render();
  resolveOverviewBatch(ctx.calls, 0, [{ session_id: 'sess-initial' }]);
  await settle();
  await settle();
  ctx.render();
  assert.equal(ctx.driver.slots[26].value, 'sess-initial');

  // Start an overview batch that stays in flight, then change range again: the in-flight
  // batch must abort, and when the newest batch's sessions leg fails, selectedSessionId
  // must reset to null so timeline effects do not query an out-of-range session.
  ctx.driver.slots[0].setter((prev) => prev - 1800_000);
  ctx.render();
  const inflightSummarySignal = ctx.calls.fetchSecuritySummary[1].args[1];
  assert.ok(inflightSummarySignal instanceof AbortSignal && !inflightSummarySignal.aborted);

  ctx.driver.slots[0].setter((prev) => prev - 3600_000);
  ctx.render();
  assert.equal(inflightSummarySignal.aborted, true, 'new overview batch must abort the in-flight previous batch');

  ctx.calls.fetchSecuritySummary[2].resolve({ state: 'ok', data: {} });
  for (let i = 8; i < 12; i += 1) {
    ctx.calls.fetchSecurityCountBy[i].resolve({ state: 'ok', data: { items: [] } });
  }
  ctx.calls.fetchSecurityEvents[2].resolve({ state: 'ok', data: { items: [] } });
  ctx.calls.fetchSecuritySessions[2].reject(new Error('sessions endpoint down'));
  await settle();
  await settle();

  ctx.render();
  assert.equal(ctx.driver.slots[23].value, null, 'failed overview sessions leg must clear securitySessions');
  assert.equal(ctx.driver.slots[26].value, null, 'failed overview sessions leg must clear selectedSessionId');

  // Enter timeline tab: loadSessions runs because securitySessions is null.
  ctx.driver.slots[2].setter('timeline');
  ctx.render();
  assert.equal(ctx.calls.fetchSecuritySessions.length, 4);
  ctx.calls.fetchSecuritySessions[3].resolve({
    state: 'ok',
    data: { items: [{ session_id: 'sess-recovered' }] },
  });
  await settle();
  ctx.render();
  assert.equal(ctx.driver.slots[26].value, 'sess-recovered');
  assert.equal(ctx.calls.fetchSecurityRuns.length, 1);
  ctx.calls.fetchSecurityRuns[0].resolve({ state: 'ok', data: { items: [] } });
  ctx.calls.fetchSecurityEvents[3].resolve({ state: 'ok', data: { items: [] } });
  await settle();

  // Direct loadSessions refresh failure must also clear both securitySessions and selectedSessionId.
  const loadSessions = ctx.peek().callbacks[3];
  const failingLoad = loadSessions();
  ctx.calls.fetchSecuritySessions[4].reject(new Error('timeline sessions failed'));
  await failingLoad;
  await settle();

  const timelineTree = ctx.render().element;
  const timelineTab = findElement(timelineTree, (el) => el.type?.name === 'TimelineTab');
  assert.ok(timelineTab);
  assert.equal(timelineTab.props.securitySessions, null);
  assert.equal(timelineTab.props.selectedSessionId, null);
  assert.equal(timelineTab.props.sessionsError, 'timeline sessions failed');
  ctx.unmount();
});

test('security drawer: closing EventDetailDrawer aborts pending detail fetch and clears stale drawer state', async () => {
  const ctx = mountSecurityObservabilityPage();
  ctx.render();
  ctx.calls.fetchSecurityStatus[0].resolve({ state: 'daemon_reachable', data: {} });
  await settle();
  ctx.render();
  resolveOverviewBatch(ctx.calls, 0);
  await settle();

  // Open drawer for event-1; request stays in flight.
  ctx.driver.slots[19].setter('event-1');
  ctx.render();
  assert.equal(ctx.calls.fetchSecurityEvent.length, 1);
  const detailSignal = ctx.calls.fetchSecurityEvent[0].args[1];
  assert.ok(detailSignal instanceof AbortSignal && !detailSignal.aborted);

  let drawer = findElement(ctx.peek().element, (el) => el.type?.name === 'EventDetailDrawer');
  assert.ok(drawer);
  assert.equal(drawer.props.loading, true);

  // Close drawer before event-1 settles: signal must abort and late rejection/resolution must drop.
  drawer.props.onClose();
  ctx.render();
  assert.equal(detailSignal.aborted, true, 'closing drawer must abort in-flight fetchSecurityEvent');

  ctx.calls.fetchSecurityEvent[0].reject(new Error('late detail failure'));
  await settle();

  assert.equal(ctx.driver.slots[20].value, null, 'late detail response must not write eventDetail');
  assert.equal(ctx.driver.slots[21].value, false, 'eventDetailLoading must reset to false');
  assert.equal(ctx.driver.slots[22].value, null, 'eventDetailError must reset to null');
  // Verify re-opening another event starts clean without any leftover error banner.
  ctx.driver.slots[19].setter('event-2');
  const reopened = ctx.render();
  drawer = findElement(reopened.element, (el) => el.type?.name === 'EventDetailDrawer');
  assert.ok(drawer);
  assert.equal(drawer.props.error, null, 'reopened drawer must not inherit a closed request error');
  ctx.unmount();
});

for (const mode of ['unreachable_state', 'status_error']) {
  test(`security status: daemon loss (${mode}) aborts in-flight loads, clears telemetry, and closes open drawer`, async () => {
    const ctx = mountSecurityObservabilityPage();
    ctx.render();
    ctx.calls.fetchSecurityStatus[0].resolve({ state: 'daemon_reachable', data: {} });
    await settle();

    ctx.render();
    resolveOverviewBatch(ctx.calls, 0, [{ session_id: 'sess-live' }]);
    await settle();

    // Open an event drawer and trigger a second overview load that stays in flight.
    ctx.driver.slots[19].setter('evt-open');
    ctx.driver.slots[0].setter((prev) => prev - 1000);
    ctx.render();
    assert.equal(ctx.calls.fetchSecuritySummary.length, 2);
    assert.equal(ctx.calls.fetchSecurityEvent.length, 1);
    const inflightOverviewSignal = ctx.calls.fetchSecuritySummary[1].args[1];
    const inflightDetailSignal = ctx.calls.fetchSecurityEvent[0].args[1];

    // Refresh status and transition to daemon loss.
    const handleRefresh = ctx.peek().callbacks[7];
    const refreshPromise = handleRefresh();
    if (mode === 'unreachable_state') {
      ctx.calls.fetchSecurityStatus[1].resolve({ state: 'daemon_unreachable', data: {} });
    } else {
      ctx.calls.fetchSecurityStatus[1].reject(new Error('status socket closed'));
    }
    await refreshPromise;
    await settle();

    assert.equal(inflightOverviewSignal.aborted, true, 'daemon loss must abort in-flight overview batch');
    assert.equal(inflightDetailSignal.aborted, true, 'daemon loss must abort in-flight event detail');

    // Late arrivals from before daemon loss must not resurrect stale telemetry.
    resolveOverviewBatch(ctx.calls, 1, [{ session_id: 'sess-ghost' }]);
    ctx.calls.fetchSecurityEvent[0].resolve({ state: 'ok', data: { event_id: 'evt-open' } });
    await settle();

    const afterTree = ctx.render().element;
    assert.equal(
      findElement(afterTree, (el) => el.type?.name === 'EventDetailDrawer'),
      null,
      'EventDetailDrawer must close when the security daemon becomes unavailable',
    );
    assert.equal(ctx.driver.slots[6].value, null, 'stale summary must be cleared on daemon loss');
    assert.equal(ctx.driver.slots[14].value, null, 'stale events must be cleared on daemon loss');
    assert.equal(ctx.driver.slots[23].value, null, 'stale sessions must be cleared on daemon loss');
    assert.equal(ctx.driver.slots[26].value, null, 'stale selectedSessionId must be cleared on daemon loss');
    ctx.unmount();
  });
}

test('security timeline & unmount: switching session/run and unmounting abort all in-flight signals without late writes', async () => {
  const ctx = mountSecurityObservabilityPage();
  ctx.render();
  ctx.calls.fetchSecurityStatus[0].resolve({ state: 'daemon_reachable', data: {} });
  await settle();

  ctx.driver.slots[2].setter('timeline');
  ctx.render();
  // On timeline tab before overview finishes, effect 3 also calls loadSessions (index 1).
  // Resolve both overview batch (index 0) and initial loadSessions (index 1) cleanly.
  if (ctx.calls.fetchSecuritySessions[1]) {
    ctx.calls.fetchSecuritySessions[1].resolve({
      state: 'ok',
      data: { items: [{ session_id: 'sess-a' }, { session_id: 'sess-b' }] },
    });
  }
  resolveOverviewBatch(ctx.calls, 0, [{ session_id: 'sess-a' }, { session_id: 'sess-b' }]);
  await settle();
  await settle();

  // Timeline effects fire for sess-a: sessionEvents + runs.
  ctx.render();
  assert.equal(ctx.calls.fetchSecurityRuns.length, 1);
  const runsASignal = ctx.calls.fetchSecurityRuns[0].args[2];
  const sessionEventsASignal = ctx.calls.fetchSecurityEvents.at(-1).args[1];
  assert.ok(runsASignal instanceof AbortSignal && !runsASignal.aborted);
  assert.ok(sessionEventsASignal instanceof AbortSignal && !sessionEventsASignal.aborted);

  ctx.calls.fetchSecurityRuns[0].resolve({
    state: 'ok',
    data: { items: [{ run_id: 'run-a1' }] },
  });
  await settle();

  // Timeline fetch starts for (sess-a, run-a1).
  ctx.render();
  assert.equal(ctx.calls.fetchSecurityTimeline.length, 1);
  const timelineASignal = ctx.calls.fetchSecurityTimeline[0].args[1];
  assert.ok(timelineASignal instanceof AbortSignal && !timelineASignal.aborted);

  // Switch selectedSessionId to sess-b while sess-a timeline & sessionEvents are still pending.
  ctx.driver.slots[26].setter('sess-b');
  ctx.render();
  assert.equal(sessionEventsASignal.aborted, true, 'session switch must abort prior session events fetch');
  assert.equal(timelineASignal.aborted, true, 'session switch must abort prior timeline fetch');

  const runsBSignal = ctx.calls.fetchSecurityRuns[1].args[2];
  const sessionEventsBSignal = ctx.calls.fetchSecurityEvents.at(-1).args[1];
  assert.ok(!runsBSignal.aborted && !sessionEventsBSignal.aborted);

  // Trigger an overview + detail load too, then unmount everything at once.
  ctx.driver.slots[19].setter('evt-unmount');
  ctx.driver.slots[0].setter((prev) => prev - 5000);
  ctx.render();
  const overviewUnmountSignal = ctx.calls.fetchSecuritySummary.at(-1).args[1];
  const detailUnmountSignal = ctx.calls.fetchSecurityEvent.at(-1).args[1];

  ctx.unmount();
  assert.equal(runsBSignal.aborted, true, 'unmount must abort pending runs fetch');
  assert.equal(sessionEventsBSignal.aborted, true, 'unmount must abort pending session-events fetch');
  assert.equal(overviewUnmountSignal.aborted, true, 'unmount must abort pending overview batch');
  assert.equal(detailUnmountSignal.aborted, true, 'unmount must abort pending event detail fetch');

  const snapshot = JSON.stringify(ctx.peek().element);
  resolveOverviewBatch(ctx.calls, 1, [{ session_id: 'late' }]);
  ctx.calls.fetchSecurityEvent.at(-1).resolve({ state: 'ok', data: { event_id: 'evt-unmount' } });
  ctx.calls.fetchSecurityRuns[1].resolve({ state: 'ok', data: { items: [{ run_id: 'late-run' }] } });
  await settle();
  assert.equal(JSON.stringify(ctx.peek().element), snapshot, 'no late response may mutate state after unmount');
});
