const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');
const babel = require('@babel/core');

function transpile(relativePath) {
  return babel.transformFileSync(join(process.cwd(), relativePath), {
    presets: [
      ['@babel/preset-env', { targets: { node: 'current' } }],
      ['@babel/preset-typescript', { isTSX: true, allExtensions: true }],
      ['@babel/preset-react', { runtime: 'classic' }],
    ],
  }).code;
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
    render(Component, props = {}) {
      driver._cursor = 0;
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
    useEffect(fn) { driver._effects.push(fn); },
    useCallback(fn) { driver._callbacks.push(fn); return fn; },
    useMemo(factory) { return factory(); },
  };
  return driver;
}

function loadPageModule(relativePath, moduleStubs, driver, extra = '') {
  const module = { exports: {} };
  const hooks = {
    useState: driver.useState,
    useRef: driver.useRef,
    useEffect: driver.useEffect,
    useCallback: driver.useCallback,
    useMemo: driver.useMemo,
  };
  const Fragment = Symbol.for('react.fragment');
  const createElement = (type, props, ...children) => ({ type, props: props ?? {}, children });
  const reactStub = {
    __esModule: true,
    Fragment,
    default: { Fragment, createElement, ...hooks },
    createElement,
    ...hooks,
  };
  const requireStub = (name) => {
    if (name === 'react') return reactStub;
    if (moduleStubs[name]) return moduleStubs[name];
    throw new Error(`unexpected require from ${relativePath}: ${name}`);
  };
  new Function('require', 'module', 'exports', transpile(relativePath) + extra)(
    requireStub, module, module.exports,
  );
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

const componentStub = (name) => ({ [name]: Object.assign(() => null, { displayName: name }) });

function collectElements(node, predicate = () => true, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) {
    for (const child of node) collectElements(child, predicate, out);
    return out;
  }
  if (predicate(node)) out.push(node);
  if (node.children) collectElements(node.children, predicate, out);
  return out;
}

function makeRechartsStub() {
  return Object.fromEntries([
    'CartesianGrid', 'Legend', 'Line', 'LineChart', 'Bar', 'BarChart',
    'ReferenceArea', 'ResponsiveContainer', 'Tooltip', 'XAxis', 'YAxis',
  ].map((name) => [name, Object.assign(() => null, { displayName: name })]));
}

function createResourceChartHarness() {
  const driver = createHooksDriver();
  const recharts = makeRechartsStub();
  const { calls, stubs } = deferredFetchStubs(['fetchSessionResources']);
  class ApiRequestError extends Error {
    constructor(status) { super(`HTTP ${status}`); this.status = status; }
  }
  const { SessionResourceChart } = loadPageModule('src/components/SessionResourceChart.tsx', {
    recharts,
    '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en-US' },
    '../utils/apiClient': { ...stubs, ApiRequestError },
  }, driver);
  return { driver, recharts, calls, SessionResourceChart };
}

function createConversationListHarness(search = '', extra = '') {
  const driver = createHooksDriver();
  const params = new URLSearchParams(search);
  const { calls, stubs } = deferredFetchStubs([
    'fetchSessions', 'fetchTraces', 'fetchAgentNames', 'fetchTimeseries',
    'fetchInterruptionCount', 'fetchInterruptionStats', 'fetchInterruptionSessionCounts',
    'fetchInterruptionConversationCounts', 'fetchLatestEvaluation', 'fetchTokenSavings',
  ]);
  const page = loadPageModule('src/pages/ConversationList.tsx', {
    recharts: makeRechartsStub(),
    'react-router-dom': { useNavigate: () => () => {}, useSearchParams: () => [params, () => {}] },
    '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en-US' },
    '../utils/datetime': { formatNsPadded: (ns) => String(ns) },
    '../utils/timeseriesBuckets': { fillModelBuckets: () => [], fillTokenBuckets: () => [] },
    '../utils/apiClient': {
      ...stubs,
      conversationInterruptionKey: (sessionId, conversationId) => `${sessionId}\u0000${conversationId}`,
      UNASSIGNED_INTERRUPTION_BUCKET: '__unassigned__',
    },
    '../components/InterruptionBadge': componentStub('InterruptionBadge'),
    '../components/InterruptionPanel': componentStub('InterruptionPanel'),
    '../components/EvaluationBadge': componentStub('EvaluationBadge'),
    '../components/EvaluationPanel': componentStub('EvaluationPanel'),
    '../components/DateTimePicker': componentStub('DateTimePicker'),
    '../components/CopyButton': componentStub('CopyButton'),
    '../components/SessionIdHelp': componentStub('SessionIdHelp'),
    '../components/SessionResourceChart': componentStub('SessionResourceChart'),
  }, driver, extra);
  const resolveQuery = (idx, opts = {}) => {
    calls.fetchSessions[idx].resolve(opts.sessions ?? []);
    calls.fetchTimeseries[idx].resolve(opts.timeseries ?? { token_series: [], model_series: [] });
    calls.fetchInterruptionCount[idx].resolve(opts.interruptionCount ?? null);
    calls.fetchInterruptionStats[idx].resolve(opts.interruptionStats ?? []);
    calls.fetchInterruptionSessionCounts[idx].resolve(opts.sessionCounts ?? []);
    calls.fetchInterruptionConversationCounts[idx].resolve(opts.convCounts ?? []);
    calls.fetchTokenSavings[idx].resolve(opts.savings ?? { sessions: [] });
  };
  return { driver, calls, page, resolveQuery };
}

test('resource chart: averages same-PID samples per second while summing distinct PIDs', async () => {
  const { driver, recharts, calls, SessionResourceChart } = createResourceChartHarness();
  const props = { sessionId: 's1', startNs: 1_000_000_000, endNs: 5_000_000_000 };
  let rendered = driver.render(SessionResourceChart, props);
  rendered.effects[0]();
  calls.fetchSessionResources[0].resolve({
    session_id: 's1',
    samples: [
      { timestamp_ns: 1_600_000_000, pid: 101, agent_name: 'a', cpu_percent: 20, memory_bytes: 100 * 1024 * 1024 },
      { timestamp_ns: 2_400_000_000, pid: 101, agent_name: 'a', cpu_percent: 40, memory_bytes: 200 * 1024 * 1024 },
      { timestamp_ns: 2_100_000_000, pid: 202, agent_name: 'a', cpu_percent: 15, memory_bytes: 50 * 1024 * 1024 },
      { timestamp_ns: 4_000_000_000, pid: 101, agent_name: 'a', cpu_percent: 10, memory_bytes: 64 * 1024 * 1024 },
    ],
    phases: [],
  });
  await settle();
  rendered = driver.render(SessionResourceChart, props);
  const chart = collectElements(rendered.element, (n) => n.type === recharts.LineChart)[0];
  assert.deepEqual(chart.props.data, [
    { timestampMs: 2_000, cpuPercent: 45, memoryMb: 200 },
    { timestampMs: 4_000, cpuPercent: 10, memoryMb: 64 },
  ]);
});

test('resource chart: clip phase bands to the sampled domain without rescaling it', async () => {
  const { driver, recharts, calls, SessionResourceChart } = createResourceChartHarness();
  const props = { sessionId: 's1', startNs: 0, endNs: 8_000_000_000 };
  const intervals = [
    [0, 1], // entirely before the samples
    [1, 3], // crosses the left edge
    [3, 5], // inside
    [5, 7], // crosses the right edge
    [7, 8], // entirely after the samples
    [1, 7], // spans the whole plot
  ];
  driver.render(SessionResourceChart, props).effects[0]();
  calls.fetchSessionResources[0].resolve({
    session_id: 's1',
    samples: [2, 3, 4, 5, 6].map(second => ({
      timestamp_ns: second * 1_000_000_000, pid: 1, agent_name: 'a', cpu_percent: 10, memory_bytes: 1024,
    })),
    phases: intervals.map(([start, end]) => ({
      kind: 'llm', start_timestamp_ns: start * 1_000_000_000, end_timestamp_ns: end * 1_000_000_000,
    })),
  });
  await settle();
  const { element } = driver.render(SessionResourceChart, props);
  const [axis] = collectElements(element, n => n.type === recharts.XAxis);
  assert.deepEqual(axis.props.domain, ['dataMin', 'dataMax']);
  const areas = collectElements(element, n => n.type === recharts.ReferenceArea);
  // Recharts defaults to discarding a band if either endpoint is outside.
  assert.deepEqual(
    areas.map(({ props }) => [props.x1, props.x2, props.ifOverflow]),
    intervals.map(([start, end]) => [start * 1000, end * 1000, 'hidden']),
  );
});

test('resource chart: clears stale timeline on prop change and guards unknown phase kinds', async () => {
  const { driver, recharts, calls, SessionResourceChart } = createResourceChartHarness();
  let rendered = driver.render(SessionResourceChart, { sessionId: 's1', startNs: 1, endNs: 2 });
  let cleanup = rendered.effects[0]();
  calls.fetchSessionResources[0].resolve({
    session_id: 's1',
    samples: [{ timestamp_ns: 1_000_000_000, pid: 1, agent_name: 'a', cpu_percent: 12, memory_bytes: 1024 * 1024 }],
    phases: [
      { kind: 'llm', start_timestamp_ns: 1_000_000_000, end_timestamp_ns: 2_000_000_000 },
      { kind: 'toString', start_timestamp_ns: 2_000_000_000, end_timestamp_ns: 3_000_000_000 },
      { kind: 'unknown_kind', start_timestamp_ns: 3_000_000_000, end_timestamp_ns: 4_000_000_000 },
    ],
  });
  await settle();
  rendered = driver.render(SessionResourceChart, { sessionId: 's1', startNs: 1, endNs: 2 });
  const areas = collectElements(rendered.element, (n) => n.type === recharts.ReferenceArea);
  assert.deepEqual(areas.map((a) => a.props.fill), ['#dbeafe', '#e5e7eb', '#e5e7eb']);

  cleanup();
  rendered = driver.render(SessionResourceChart, { sessionId: 's2', startNs: 1, endNs: 2 });
  cleanup = rendered.effects[0]();
  assert.equal(driver.slots[0].value, null, 'stale timeline must clear immediately on prop change');
  calls.fetchSessionResources[1].reject(new Error('resource failure'));
  await settle();
  assert.equal(driver.slots[0].value, null);
  assert.equal(driver.slots[2].value, 'resource failure');

  cleanup();
  rendered = driver.render(SessionResourceChart, { sessionId: 's3', startNs: 1, endNs: 2 });
  rendered.effects[0]();
  assert.equal(driver.slots[2].value, null, 'stale error must clear on subsequent prop change');
});

test('conversation list: rejects invalid, overflowing, and inverted URL timestamps', () => {
  const defaultSpan = 24 * 3600 * 1000;
  for (const qs of [
    'start=abc&end=def', 'start=-100&end=1000', 'start=0&end=1000',
    'start=1.0000001&end=2', 'start=0x10&end=0x20', 'start=1e3&end=1e6',
    'start=9223372036855&end=9223372036856', 'start=Infinity&end=2000', 'start=2000000&end=1000000',
  ]) {
    const before = Date.now();
    const { driver, page } = createConversationListHarness(qs);
    driver.render(page.ConversationList);
    const after = Date.now();
    assert.ok(driver.slots[1].value >= before && driver.slots[1].value <= after, qs);
    assert.equal(driver.slots[1].value - driver.slots[0].value, defaultSpan, qs);
    assert.equal(driver.slots[2].value, defaultSpan, qs);
  }
  const { driver, page } = createConversationListHarness('start=1&end=9223372036854');
  driver.render(page.ConversationList);
  assert.deepEqual([driver.slots[0].value, driver.slots[1].value, driver.slots[2].value], [1, 9_223_372_036_854, null]);
});

test('conversation list: commits queryRangeNs and savings links only on successful queries', async () => {
  const { driver, calls, page, resolveQuery } = createConversationListHarness(
    'start=1700000000000&end=1700003600000&agent=claude',
  );
  const sess = {
    session_id: 'sess-1', conversation_count: 1, first_seen_ns: 1, last_seen_ns: 2,
    total_input_tokens: 10, total_output_tokens: 5, model: 'm', agent_name: 'claude',
  };
  let rendered = driver.render(page.ConversationList);
  for (const effect of rendered.effects) effect();
  calls.fetchAgentNames[0].resolve(['claude', 'codex']);
  resolveQuery(0, {
    sessions: [sess],
    savings: { sessions: [{ session_id: 'sess-1', compounded_saved: 420, saved_tokens: 420 }] },
  });
  await settle();
  await settle();
  rendered = driver.render(page.ConversationList);

  const savingsParams = (element) => {
    const link = collectElements(
      element,
      (n) => n.type === 'a' && typeof n.props.href === 'string' && n.props.href.startsWith('#/savings?'),
    )[0];
    return new URLSearchParams(link.props.href.slice('#/savings?'.length));
  };
  assert.equal(savingsParams(rendered.element).get('agent'), 'claude');

  // Unqueried filter edits must not change the displayed savings link.
  driver.slots[0].setter(1700100000000);
  driver.slots[1].setter(1700103600000);
  driver.slots[4].setter('codex');
  rendered = driver.render(page.ConversationList);
  assert.equal(savingsParams(rendered.element).get('start'), '1700000000000');
  assert.equal(savingsParams(rendered.element).get('end'), '1700003600000');
  assert.equal(savingsParams(rendered.element).get('agent'), 'claude');

  // Failed query must leave committed queryRangeNs and savings link intact.
  const failed = rendered.callbacks[4]();
  calls.fetchSessions[1].reject(new Error('query failed'));
  await failed;
  await settle();
  rendered = driver.render(page.ConversationList);
  assert.deepEqual(driver.slots[12].value, [1700000000000 * 1_000_000, 1700003600000 * 1_000_000]);
  assert.equal(savingsParams(rendered.element).get('agent'), 'claude');

  // Successful query commits the new range and agent.
  const succeeded = rendered.callbacks[4]();
  resolveQuery(2, {
    sessions: [{ ...sess, agent_name: 'codex' }],
    savings: { sessions: [{ session_id: 'sess-1', compounded_saved: 99, saved_tokens: 99 }] },
  });
  await succeeded;
  await settle();
  rendered = driver.render(page.ConversationList);
  assert.deepEqual(driver.slots[12].value, [1700100000000 * 1_000_000, 1700103600000 * 1_000_000]);
  assert.equal(savingsParams(rendered.element).get('start'), '1700100000000');
  assert.equal(savingsParams(rendered.element).get('end'), '1700103600000');
  assert.equal(savingsParams(rendered.element).get('agent'), 'codex');
});

test('conversation list: only a successful query resets pagination, even after paging while loading', async () => {
  const { driver, calls, page, resolveQuery } = createConversationListHarness();
  const sessions = Array.from({ length: 11 }, (_, i) => ({
    session_id: `s${i + 1}`, conversation_count: 1, first_seen_ns: 1, last_seen_ns: 2,
    total_input_tokens: 1, total_output_tokens: 1, model: 'm', agent_name: i < 2 ? 'claude' : 'codex',
  }));
  const elements = () => collectElements(driver.render(page.ConversationList).element);
  const button = label => elements().find(n => n.type === 'button' && n.children.includes(label));
  const visible = () => elements().filter(n => n.props['aria-controls']?.startsWith('session-details-'))
    .map(n => n.props['aria-label']);

  for (const effect of driver.render(page.ConversationList).effects) effect();
  calls.fetchAgentNames[0].resolve(['claude', 'codex']);
  resolveQuery(0, { sessions });
  await settle();
  assert.equal(visible().length, 10);
  elements().find(n => n.type === 'select').props.onChange({ target: { value: 'claude' } });
  const query = button('common.query').props.onClick();
  assert.equal(button('common.querying').props.disabled, true);
  button(2).props.onClick();
  assert.deepEqual(visible(), ['common.expand s11']);

  resolveQuery(1, { sessions });
  await query;
  assert.deepEqual(visible(), ['common.expand s1', 'common.expand s2']);
  assert.equal(button('common.next'), undefined);

  elements().find(n => n.type === 'select').props.onChange({ target: { value: '' } });
  const reload = button('common.query').props.onClick();
  resolveQuery(2, { sessions });
  await reload;
  button('common.next').props.onClick();
  const failed = button('common.query').props.onClick();
  calls.fetchSessions[3].reject(new Error('query failed'));
  await failed;
  assert.deepEqual(visible(), ['common.expand s11'], 'the previous results keep their page on failure');
});

test('conversation list: TraceSubTable key includes endNs and resets rows/panels on endNs change', async () => {
  const { driver, calls, page, resolveQuery } = createConversationListHarness('start=1000&end=2000');
  const sess = {
    session_id: 'sess-1', conversation_count: 1, first_seen_ns: 1, last_seen_ns: 2,
    total_input_tokens: 1, total_output_tokens: 1, model: 'm', agent_name: 'a',
  };
  let rendered = driver.render(page.ConversationList);
  for (const effect of rendered.effects) effect();
  calls.fetchAgentNames[0].resolve(['a']);
  resolveQuery(0, { sessions: [sess] });
  await settle();
  await settle();
  driver.slots[19].setter('sess-1');
  rendered = driver.render(page.ConversationList);
  assert.equal(
    collectElements(rendered.element, (n) => n.type?.name === 'TraceSubTable')[0].props.key,
    'sess-1-1000000000-2000000000',
  );

  driver.slots[1].setter(3000);
  rendered = driver.render(page.ConversationList);
  const req = rendered.callbacks[4]();
  resolveQuery(1, { sessions: [sess] });
  await req;
  await settle();
  rendered = driver.render(page.ConversationList);
  assert.equal(
    collectElements(rendered.element, (n) => n.type?.name === 'TraceSubTable')[0].props.key,
    'sess-1-1000000000-3000000000',
  );

  const sub = createConversationListHarness('', '\nmodule.exports.TraceSubTable = TraceSubTable;');
  const baseProps = {
    sessionId: 'sess-1', detailsId: 'd-1',
    conversationInterruptionCounts: new Map(), startNs: 1000, endNs: 2000,
  };
  let subRendered = sub.driver.render(sub.page.TraceSubTable, baseProps);
  const cleanup = subRendered.effects[0]();
  sub.calls.fetchTraces[0].resolve([{
    conversation_id: 'conv-1', call_count: 1, total_input_tokens: 1, total_output_tokens: 1,
    start_ns: 1, end_ns: 2, user_query: 'hi', model: 'm',
  }]);
  await settle();
  sub.driver.slots[4].setter('conv-1');
  sub.driver.slots[5].setter('conv-1');
  cleanup();
  subRendered = sub.driver.render(sub.page.TraceSubTable, { ...baseProps, endNs: 3000 });
  subRendered.effects[0]();
  assert.deepEqual(sub.driver.slots[0].value, []);
  assert.equal(sub.driver.slots[4].value, null);
  assert.equal(sub.driver.slots[5].value, null);
});

test('conversation list: canonicalizes agent case-insensitively and guards handleResolvedEvent from NaN', async () => {
  const { driver, calls, page, resolveQuery } = createConversationListHarness('agent=qoder');
  const sev = { critical: 0, high: 2, medium: 0, low: 0 };
  let rendered = driver.render(page.ConversationList);
  for (const effect of rendered.effects) effect();
  calls.fetchAgentNames[0].resolve(['Qoder', 'Claude']);
  resolveQuery(0, {
    interruptionCount: { total: 3, by_severity: { ...sev } },
    sessionCounts: [{ session_id: 's1', total: 3, by_severity: { ...sev }, types: [] }],
    convCounts: [{ session_id: 's1', conversation_id: 'c1', total: 3, by_severity: { ...sev }, types: [] }],
  });
  await settle();
  await settle();
  assert.equal(driver.slots[4].value, 'Qoder');

  rendered = driver.render(page.ConversationList);
  rendered.callbacks[0]({
    interruption_id: 'e1', severity: 'toString', interruption_type: 'other',
    session_id: 's1', trace_id: null, conversation_id: 'c1',
  });
  assert.deepEqual(driver.slots[14].value.by_severity, sev);
  assert.equal(Object.prototype.hasOwnProperty.call(driver.slots[14].value.by_severity, 'toString'), false);
  assert.deepEqual(driver.slots[16].value.get('s1').by_severity, sev);
  assert.deepEqual(driver.slots[17].value.get('s1\u0000c1').by_severity, sev);

  rendered.callbacks[0]({
    interruption_id: 'e2', severity: 'high', interruption_type: 'loop',
    session_id: 's1', trace_id: null, conversation_id: 'c1',
  });
  assert.equal(driver.slots[14].value.by_severity.high, 1);
  assert.equal(driver.slots[16].value.get('s1').by_severity.high, 1);
  assert.equal(driver.slots[17].value.get('s1\u0000c1').by_severity.high, 1);

  const missingReq = rendered.callbacks[2](1000, 2000);
  calls.fetchAgentNames[1].resolve(['Claude']);
  await missingReq;
  assert.equal(driver.slots[4].value, '');
});

test('conversation list: unmount invalidates in-flight loads and StrictMode remount recovers cleanly', async () => {
  const unmounted = createConversationListHarness('agent=qoder');
  const firstRender = unmounted.driver.render(unmounted.page.ConversationList);
  const cleanups = firstRender.effects.map((fn) => fn()).filter((fn) => typeof fn === 'function');
  assert.equal(cleanups.length, 2);
  for (const cleanup of cleanups) cleanup();
  unmounted.calls.fetchAgentNames[0].resolve(['Other']);
  unmounted.resolveQuery(0, {
    sessions: [{
      session_id: 'stale-sess', conversation_count: 1, first_seen_ns: 1, last_seen_ns: 2,
      total_input_tokens: 1, total_output_tokens: 1, model: 'm', agent_name: 'qoder',
    }],
  });
  await settle();
  await settle();
  assert.deepEqual(unmounted.driver.slots[3].value, []);
  assert.equal(unmounted.driver.slots[4].value, 'qoder');
  assert.deepEqual(unmounted.driver.slots[6].value, []);

  const strict = createConversationListHarness();
  const strictRender = strict.driver.render(strict.page.ConversationList);
  for (const cleanup of strictRender.effects.map((fn) => fn())) cleanup();
  strictRender.effects.map((fn) => fn());
  assert.equal(strict.calls.fetchAgentNames.length, 2);
  assert.equal(strict.calls.fetchSessions.length, 2);

  strict.calls.fetchAgentNames[1].resolve(['FreshAgent']);
  strict.resolveQuery(1, {
    sessions: [{
      session_id: 'fresh-sess', conversation_count: 1, first_seen_ns: 1, last_seen_ns: 2,
      total_input_tokens: 5, total_output_tokens: 5, model: 'm', agent_name: 'FreshAgent',
    }],
  });
  await settle();
  await settle();
  strict.calls.fetchAgentNames[0].resolve(['StaleAgent']);
  strict.resolveQuery(0, {
    sessions: [{
      session_id: 'stale-sess', conversation_count: 1, first_seen_ns: 1, last_seen_ns: 2,
      total_input_tokens: 9, total_output_tokens: 9, model: 'm', agent_name: 'StaleAgent',
    }],
  });
  await settle();
  await settle();
  assert.deepEqual(strict.driver.slots[3].value, ['FreshAgent']);
  assert.deepEqual(strict.driver.slots[6].value.map((s) => s.session_id), ['fresh-sess']);
  assert.equal(strict.driver.slots[7].value, false);
  assert.equal(strict.driver.slots[11].value, false);
});
