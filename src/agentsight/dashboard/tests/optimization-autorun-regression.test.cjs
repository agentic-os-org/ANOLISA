const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');

// Behavioral regression for the optimization page's auto-run:
//
// The page loads the stored results, and a separate effect fills in whatever
// the visit did not find — "all dimensions idle" means a first visit, so it
// starts the six dimension analyses (each one an LLM call) without the user
// asking. A history *read* that failed also leaves the progress map idle, so
// the page could not tell "this session was never analyzed" from "the read
// failed", and auto-started the paid analyses off the back of a 5xx.
//
// The real page code is transpiled with the dashboard's babel toolchain and
// driven with the minimal hooks driver used by the sibling deferred suites:
// every effect is recorded and the test decides when to fire it, exactly like
// React firing effects after a render.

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
    render(Component, props = {}) {
      driver._cursor = 0;
      driver._memoIndex = 0;
      driver._callbackIndex = 0;
      driver._effects = [];
      const element = Component(props);
      return { element, effects: driver._effects };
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
      const cached = driver._callbackCache?.[index];
      const stable = cached
        && cached.deps.length === depList.length
        && cached.deps.every((dep, i) => Object.is(dep, depList[i]));
      if (!stable) {
        driver._callbackCache = driver._callbackCache ?? [];
        driver._callbackCache[index] = { fn, deps: depList };
      }
      return stable ? cached.fn : fn;
    },
    useMemo(factory, deps) {
      const index = driver._memoIndex;
      driver._memoIndex += 1;
      const depList = Array.isArray(deps) ? deps : [];
      const cached = driver._memos?.[index];
      if (cached
          && cached.deps.length === depList.length
          && cached.deps.every((dep, i) => Object.is(dep, depList[i]))) {
        return cached.value;
      }
      const value = factory();
      driver._memos = driver._memos ?? [];
      driver._memos[index] = { value, deps: depList };
      return value;
    },
  };
  return driver;
}

function loadPageModule(relativePath, moduleStubs, driver) {
  const code = transpile(relativePath);
  const module = { exports: {} };
  const hooks = {
    useState: driver.useState,
    useRef: driver.useRef,
    useEffect: driver.useEffect,
    useCallback: driver.useCallback,
    useMemo: driver.useMemo,
  };
  // The page under test is a dispatcher: `OptimizationPage` renders
  // `SessionAnalysisView`, which is the component that owns the hooks under
  // test. Rendering a function element eagerly (instead of returning the
  // element) drives that child exactly like React mounting it, so its hooks
  // land in the driver.
  const createElement = (type, props, ...children) => {
    const element = { type, props, children };
    if (typeof type === 'function') return type({ ...props, children });
    return element;
  };
  const reactStub = {
    __esModule: true,
    default: { createElement, ...hooks },
    createElement,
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

function buildPage(moduleStubs) {
  const driver = createHooksDriver();
  const module = loadPageModule('src/pages/OptimizationPage.tsx', moduleStubs, driver);
  const Page = module.OptimizationPage;
  assert.equal(typeof Page, 'function', 'OptimizationPage must be a component');
  // React fires every effect of a render once; the driver records them, so a
  // test drives the page by firing them all after each render.
  const render = () => {
    const rendered = driver.render(Page, {});
    for (const effect of rendered.effects) effect();
    return rendered;
  };
  return { driver, render };
}

function baseStubs(overrides = {}) {
  return {
    'react-router-dom': { useNavigate: () => () => {}, useParams: () => ({ sessionId: 'sess-1' }) },
    recharts: {
      Cell: () => null,
      Pie: () => null,
      PieChart: () => null,
      ResponsiveContainer: () => null,
      Tooltip: () => null,
    },
    '../utils/apiClient': {
      fetchOptimizeResults: async () => ({}),
      fetchOptimizeHistory: async () => ({ runs: [] }),
      runOptimizeDimension: async () => ({}),
      ApiRequestError: class ApiRequestError extends Error {},
      ...overrides.apiClient,
    },
    '../utils/clipboard': { copyText: () => {} },
    '../utils/formatDuration': { formatDurationSecs: (seconds) => String(seconds) },
    '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en-US' },
    '../utils/accuracyAttribution': { fixLocusDiverges: () => false, fixLocusLabel: (value) => value },
    '../utils/richText': { RichText: ({ children }) => children },
    '../components/TokenFlameChart': { __esModule: true, default: () => null },
  };
}

test('optimization: a failed history read does not auto-start the paid analyses', async () => {
  const history = deferred();
  const dimensionCalls = [];
  const { render } = buildPage(baseStubs({
    apiClient: {
      fetchOptimizeResults: () => history.promise,
      runOptimizeDimension: (_sessionId, dimension) => {
        dimensionCalls.push(dimension);
        return new Promise(() => {});
      },
    },
  }));

  render();                       // mount: the history read starts, pending
  history.reject(new Error('boom'));  // the read failed
  await settle();
  await settle();
  render();                       // the page re-renders with loading finished

  assert.deepEqual(
    dimensionCalls,
    [],
    'a failed history read must not be mistaken for "never analyzed" and start the dimension analyses',
  );
});

test('optimization: a first visit still starts every dimension', async () => {
  const dimensionCalls = [];
  const { render } = buildPage(baseStubs({
    apiClient: {
      // A successful read that carries no stored dimension: a genuine first
      // visit, which is the case the auto-run exists for.
      fetchOptimizeResults: async () => ({}),
      runOptimizeDimension: (_sessionId, dimension) => {
        dimensionCalls.push(dimension);
        return new Promise(() => {});
      },
    },
  }));

  render();
  await settle();
  await settle();
  render();

  assert.deepEqual(
    dimensionCalls.sort(),
    ['accuracy', 'cost', 'cost-waste', 'perf', 'perf-issues', 'summary'],
    'a session with no stored results must still analyze every dimension',
  );
});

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

function collectElements(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  out.push(node);
  for (const child of node.children ?? []) {
    if (Array.isArray(child)) child.forEach((item) => collectElements(item, out));
    else collectElements(child, out);
  }
  return out;
}

function elementText(node, out = []) {
  if (node == null || typeof node === 'boolean') return out;
  if (typeof node === 'string' || typeof node === 'number') {
    out.push(String(node));
    return out;
  }
  if (Array.isArray(node)) {
    node.forEach((item) => elementText(item, out));
    return out;
  }
  if (typeof node === 'object') {
    (node.children ?? []).forEach((child) => elementText(child, out));
  }
  return out;
}

function loadRawModule(relativePath, moduleStubs = {}, defaultDriver = null) {
  const code = transpile(relativePath);
  const module = { exports: {} };
  const getDriver = () => loadRawModule._currentDriver ?? defaultDriver;
  const hooks = defaultDriver
    ? {
      useState: (...a) => getDriver().useState(...a),
      useRef: (...a) => getDriver().useRef(...a),
      useEffect: (...a) => getDriver().useEffect(...a),
      useCallback: (...a) => getDriver().useCallback(...a),
      useMemo: (...a) => getDriver().useMemo(...a),
    }
    : {};
  const createElement = (type, props, ...children) => ({ type, props: props ?? {}, children });
  const Fragment = Symbol.for('react.fragment');
  const reactStub = {
    __esModule: true,
    default: { createElement, Fragment, ...hooks },
    createElement,
    Fragment,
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

function createSubDriver() {
  const base = createHooksDriver();
  const origRender = base.render.bind(base);
  base.render = (Comp, props = {}) => {
    const prev = loadRawModule._currentDriver;
    loadRawModule._currentDriver = base;
    try {
      return origRender(Comp, props);
    } finally {
      loadRawModule._currentDriver = prev;
    }
  };
  return base;
}

test('apiClient: fetchOptimizeHistory and fetchOptimizeResults forward AbortSignal', async (t) => {
  const realFetch = global.fetch;
  t.after(() => {
    global.fetch = realFetch;
  });

  const apiClient = loadRawModule('src/utils/apiClient.ts', {
    '../types/optimization': {},
  });

  const recorded = [];
  global.fetch = async (url, init) => {
    recorded.push({ url, init });
    return new Response(JSON.stringify([]), { status: 200 });
  };

  const controller = new AbortController();
  await apiClient.fetchOptimizeHistory(50, controller.signal);
  await apiClient.fetchOptimizeResults('sess-abort', controller.signal);
  await apiClient.runOptimizeDimension('sess-abort', 'perf');

  assert.equal(recorded.length, 3);
  assert.match(recorded[0].url, /\/api\/optimize\/results\?limit=50$/);
  assert.equal(recorded[0].init.signal, controller.signal);
  assert.match(recorded[1].url, /\/api\/optimize\/sessions\/sess-abort\/results$/);
  assert.equal(recorded[1].init.signal, controller.signal);
  assert.match(recorded[2].url, /\/api\/optimize\/sessions\/sess-abort\/perf$/);
  assert.equal(recorded[2].init.method, 'POST');
  assert.equal('signal' in recorded[2].init, false);

  recorded.length = 0;
  await apiClient.fetchOptimizeHistory(10);
  await apiClient.fetchOptimizeResults('sess-no-signal');
  for (const call of recorded) {
    assert.equal('signal' in call.init, false);
  }
});

test('optimization entry history: retry after failure clears prior error banner, clears stale rows on error, and aborts on cleanup', async () => {
  const driver = createHooksDriver();
  const historyCalls = [];
  let currentTranslator = (key, params) => (params ? `${key}:${JSON.stringify(params)}` : key);

  const mod = loadRawModule('src/pages/OptimizationPage.tsx', {
    'react-router-dom': { useNavigate: () => () => {}, useParams: () => ({}) },
    recharts: {},
    '../utils/apiClient': {
      fetchOptimizeHistory: (limit, signal) => {
        const d = deferred();
        historyCalls.push({ limit, signal, ...d });
        return d.promise;
      },
      fetchOptimizeResults: async () => ({}),
      runOptimizeDimension: async () => ({}),
      ApiRequestError: class ApiRequestError extends Error {},
    },
    '../utils/clipboard': { copyText: () => {} },
    '../utils/formatDuration': { formatDurationSecs: String },
    '../i18n': {
      useI18n: () => ({ t: currentTranslator }),
      useLocaleTag: () => 'en-US',
    },
    '../utils/accuracyAttribution': { fixLocusDiverges: () => false, fixLocusLabel: (v) => v },
    '../utils/richText': { RichText: ({ children }) => children },
    '../components/TokenFlameChart': { __esModule: true, default: () => null },
  }, driver);

  const EntryView = driver.render(mod.OptimizationPage).element.type;
  driver.slots.length = 0;

  // 1. Initial load succeeds with one row.
  let rendered = driver.render(EntryView);
  let cleanup = rendered.effects[0]();
  assert.equal(historyCalls.length, 1);
  assert.ok(historyCalls[0].signal instanceof AbortSignal && !historyCalls[0].signal.aborted);
  historyCalls[0].resolve([{
    session_id: 'sess-ok',
    dimensions: ['perf'],
    created_at_ns: 1_000_000,
    updated_at_ns: 2_000_000,
  }]);
  await settle();
  rendered = driver.render(EntryView);
  assert.ok(elementText(rendered.element).join('').includes('sess-ok'));

  // 2. Locale switch triggers a reload that stays in flight, then another locale switch aborts it.
  cleanup();
  assert.equal(historyCalls[0].signal.aborted, true);
  currentTranslator = (key, params) => (params ? `zh:${key}:${JSON.stringify(params)}` : `zh:${key}`);
  rendered = driver.render(EntryView);
  cleanup = rendered.effects[0]();
  assert.equal(historyCalls.length, 2);
  assert.ok(!historyCalls[1].signal.aborted);

  cleanup();
  assert.equal(historyCalls[1].signal.aborted, true, 'cleanup must abort in-flight fetchOptimizeHistory');

  // 3. Next reload fails: stale rows from step 1 must clear and error banner must appear.
  currentTranslator = (key, params) => (params ? `en2:${key}:${JSON.stringify(params)}` : `en2:${key}`);
  rendered = driver.render(EntryView);
  cleanup = rendered.effects[0]();
  historyCalls[2].reject(new Error('history 502'));
  await settle();
  rendered = driver.render(EntryView);
  const failedText = elementText(rendered.element).join('');
  assert.ok(!failedText.includes('sess-1'), 'failed history reload must clear stale history rows');
  assert.ok(failedText.includes('history 502'));

  // 4. Subsequent reload succeeds: prior error banner MUST clear so loaded rows are visible!
  cleanup();
  currentTranslator = (key, params) => (params ? `en3:${key}:${JSON.stringify(params)}` : `en3:${key}`);
  rendered = driver.render(EntryView);
  cleanup = rendered.effects[0]();
  historyCalls[3].resolve([{
    session_id: 'sess-recovered',
    dimensions: ['accuracy'],
    created_at_ns: 3_000_000,
    updated_at_ns: 4_000_000,
  }]);
  await settle();
  rendered = driver.render(EntryView);
  const textAfterRecovery = elementText(rendered.element).join('');
  assert.ok(!textAfterRecovery.includes('history 502'), 'successful reload must clear prior error banner');
  assert.ok(textAfterRecovery.includes('sess-recovered'), 'recovered history table must render instead of staying masked');
  cleanup();
});

test('optimization analysis: session switch and unmount abort fetchOptimizeResults, and partial accuracy retry clears stale errors', async () => {
  const driver = createHooksDriver();
  const resultCalls = [];
  const dimCalls = [];
  const FakeApiError = class ApiRequestError extends Error {
    constructor(status, body) {
      super(`HTTP ${status}`);
      this.status = status;
      this.body = body;
    }
  };
  const stableT = (key, params) => (params ? `${key}:${JSON.stringify(params)}` : key);

  const mod = loadRawModule('src/pages/OptimizationPage.tsx', {
    'react-router-dom': { useNavigate: () => () => {}, useParams: () => ({ sessionId: 'sess-a' }) },
    recharts: {},
    '../utils/apiClient': {
      fetchOptimizeResults: (sessionId, signal) => {
        const d = deferred();
        resultCalls.push({ sessionId, signal, ...d });
        return d.promise;
      },
      fetchOptimizeHistory: async () => [],
      runOptimizeDimension: (sessionId, dim) => {
        const d = deferred();
        dimCalls.push({ sessionId, dim, ...d });
        return d.promise;
      },
      ApiRequestError: FakeApiError,
    },
    '../utils/clipboard': { copyText: () => {} },
    '../utils/formatDuration': { formatDurationSecs: String },
    '../i18n': { useI18n: () => ({ t: stableT }), useLocaleTag: () => 'en-US' },
    '../utils/accuracyAttribution': { fixLocusDiverges: () => false, fixLocusLabel: (v) => v },
    '../utils/richText': { RichText: ({ children }) => children },
    '../components/TokenFlameChart': { __esModule: true, default: () => null },
  }, driver);

  const AnalysisComp = driver.render(mod.OptimizationPage).element.type;
  driver.slots.length = 0;

  // Mount sess-a, then switch to sess-b before sess-a's results settle: sess-a signal must abort.
  let rA = driver.render(AnalysisComp, { sessionId: 'sess-a' });
  const cleanupA = rA.effects[0]();
  assert.equal(resultCalls.length, 1);
  assert.ok(resultCalls[0].signal instanceof AbortSignal && !resultCalls[0].signal.aborted);

  cleanupA();
  assert.equal(resultCalls[0].signal.aborted, true, 'leaving sess-a must abort in-flight fetchOptimizeResults');

  // Mount sess-b with stored perf/cost/perf_issues/cost_waste so ONLY summary & accuracy are missing.
  let rB = driver.render(AnalysisComp, { sessionId: 'sess-b' });
  const cleanupB = rB.effects[0]();
  resultCalls[1].resolve({
    summary: null,
    perf: { wall_secs: 10, model_secs: 4, tool_secs: 3, idle_secs: 3, tool_count: 1, top_slow: [] },
    perf_issues: { items: [] },
    cost: { total_events: 2, total_chars: 100, findings: [] },
    cost_waste: { items: [] },
    accuracy: null,
  });
  await settle();
  await settle();

  // Auto-run backfills missing 'summary' and 'accuracy'.
  rB = driver.render(AnalysisComp, { sessionId: 'sess-b' });
  rB.effects[1]();
  assert.deepEqual(dimCalls.map((c) => c.dim), ['summary', 'accuracy']);

  // Fail summary with llm_not_configured: banner must appear; then resolve accuracy: banner must clear.
  dimCalls[0].reject(new FakeApiError(400, { error: 'llm_not_configured', message: 'configure key' }));
  await settle();
  rB = driver.render(AnalysisComp, { sessionId: 'sess-b' });
  assert.ok(
    elementText(rB.element).join('').includes('opt.llm.notConfiguredHint'),
    '400 llm_not_configured must render LLM configuration banner',
  );

  dimCalls[1].resolve({
    extraction: { final_answer: 'fixed' },
    failures: [],
    issues: [],
  });
  await settle();
  rB = driver.render(AnalysisComp, { sessionId: 'sess-b' });
  assert.ok(
    !elementText(rB.element).join('').includes('opt.llm.notConfiguredHint'),
    'succeeding LLM dimension must clear stale llmNotConfigured banner',
  );

  // Trigger full reanalysis, fail accuracy, settle other dims, then trigger reanalysis again:
  // starting the retry must clear stale analyzeError immediately before the new request settles.
  const reanalyzeBtn = findElement(
    rB.element,
    (el) => el.type === 'button' && elementText(el).join('').includes('opt.session.action.reanalyze'),
  );
  assert.ok(reanalyzeBtn, 'reanalyze button must be rendered');
  reanalyzeBtn.props.onClick();
  const secondBatch = dimCalls.slice(2);
  assert.equal(secondBatch.length, 6);
  for (const call of secondBatch) {
    if (call.dim === 'accuracy') {
      call.reject(new Error('acc timeout'));
    } else if (call.dim === 'perf') {
      call.resolve({ wall_secs: 10, model_secs: 4, tool_secs: 3, idle_secs: 3, tool_count: 1, top_slow: [] });
    } else if (call.dim === 'cost') {
      call.resolve({ total_events: 2, total_chars: 100, findings: [] });
    } else if (call.dim === 'summary') {
      call.resolve({ goal: 'g', process: ['p'], outcome: 'o' });
    } else {
      call.resolve({ items: [] });
    }
  }
  await settle();
  rB = driver.render(AnalysisComp, { sessionId: 'sess-b' });
  assert.ok(
    elementText(rB.element).join('').includes('acc timeout'),
    'accuracy failure must render analyzeError banner',
  );

  const retryBtn = findElement(
    rB.element,
    (el) => el.type === 'button' && elementText(el).join('').includes('opt.session.action.reanalyze'),
  );
  assert.ok(retryBtn);
  retryBtn.props.onClick();
  rB = driver.render(AnalysisComp, { sessionId: 'sess-b' });
  assert.ok(
    !elementText(rB.element).join('').includes('acc timeout'),
    'starting accuracy retry must clear stale analyzeError immediately',
  );
  cleanupB();
});

test('optimization tabs & legacy payloads: secondary LLM error shows error indicator instead of done checkmark and partial payloads do not crash', async () => {
  const driver = createHooksDriver();
  const stableT = (key, params) => (params ? `${key}:${JSON.stringify(params)}` : key);

  const mod = loadRawModule('src/pages/OptimizationPage.tsx', {
    'react-router-dom': { useNavigate: () => () => {}, useParams: () => ({ sessionId: 'sess-partial' }) },
    recharts: {
      Cell: () => null,
      Pie: () => null,
      PieChart: () => null,
      ResponsiveContainer: ({ children }) => ({ type: 'div', props: {}, children: [children] }),
      Tooltip: () => null,
    },
    '../utils/apiClient': {
      fetchOptimizeResults: async () => ({
        summary: { goal: 'g', process: [], outcome: 'o' },
        // Legacy/partial stored payloads omitting optional sub-arrays (top_slow, findings, items):
        perf: { wall_secs: 12, model_secs: 5, tool_secs: 4, idle_secs: 3, tool_count: 2 },
        perf_issues: null,
        cost: { total_events: 4, total_chars: 200 },
        cost_waste: null,
        accuracy: { extraction: { final_answer: 'ok' }, failures: [], issues: [] },
      }),
      fetchOptimizeHistory: async () => [],
      runOptimizeDimension: () => Promise.reject(new Error('llm timeout')),
      ApiRequestError: class ApiRequestError extends Error {},
    },
    '../utils/clipboard': { copyText: () => {} },
    '../utils/formatDuration': { formatDurationSecs: String },
    '../i18n': { useI18n: () => ({ t: stableT }), useLocaleTag: () => 'en-US' },
    '../utils/accuracyAttribution': { fixLocusDiverges: () => false, fixLocusLabel: (v) => v },
    '../utils/richText': { RichText: ({ children }) => children },
    '../components/TokenFlameChart': { __esModule: true, default: () => null },
  }, driver);

  const AnalysisComp = driver.render(mod.OptimizationPage).element.type;
  driver.slots.length = 0;

  let rendered = driver.render(AnalysisComp, { sessionId: 'sess-partial' });
  rendered.effects[0]();
  await settle();
  await settle();

  // Trigger backfill for missing perfIssues & costWaste, which both reject.
  rendered = driver.render(AnalysisComp, { sessionId: 'sess-partial' });
  rendered.effects[1]();
  await settle();
  await settle();

  rendered = driver.render(AnalysisComp, { sessionId: 'sess-partial' });
  const analysisViewEl = findElement(rendered.element, (el) => typeof el.type === 'function' && el.type.name === 'AnalysisView');
  assert.ok(analysisViewEl, 'AnalysisView must render');

  const viewDriver = createSubDriver();
  const viewTree = viewDriver.render(analysisViewEl.type, analysisViewEl.props).element;
  const tabs = collectElements(viewTree).filter((el) => el.props?.role === 'tab');
  assert.equal(tabs.length, 3);

  const perfTabText = elementText(tabs[1]).join('');
  const costTabText = elementText(tabs[2]).join('');
  assert.ok(perfTabText.includes('✗') && !perfTabText.includes('✓'), 'perf tab must show error mark when perfIssues failed');
  assert.ok(costTabText.includes('✗') && !costTabText.includes('✓'), 'cost tab must show error mark when costWaste failed');

  // Render PerfSection and CostSection children directly to verify missing top_slow/findings do not crash.
  const perfSecEl = findElement(viewTree, (el) => typeof el.type === 'function' && el.type.name === 'PerfSection');
  assert.ok(perfSecEl, 'PerfSection must still render base stats when perfIssues failed');
  const perfSecDriver = createSubDriver();
  assert.doesNotThrow(() => perfSecDriver.render(perfSecEl.type, perfSecEl.props));

  // Switch to cost tab and verify CostSection handles missing cost.findings without TypeError.
  tabs[2].props.onClick();
  const costViewTree = viewDriver.render(analysisViewEl.type, analysisViewEl.props).element;
  const costSecEl = findElement(costViewTree, (el) => typeof el.type === 'function' && el.type.name === 'CostSection');
  assert.ok(costSecEl, 'CostSection must render base stats when costWaste failed');
  const costSecDriver = createSubDriver();
  assert.doesNotThrow(() => costSecDriver.render(costSecEl.type, costSecEl.props));
});

test('optimization IssueTable & CopyBtn: IssueTable resets stale expanded index on dataset replacement and CopyBtn cleans up timers', (t) => {
  const realSetTimeout = global.setTimeout;
  const realClearTimeout = global.clearTimeout;
  const timers = new Map();
  const clearedIds = [];
  let nextId = 0;

  global.setTimeout = (fn, ms) => {
    const id = ++nextId;
    timers.set(id, { fn, ms });
    return id;
  };
  global.clearTimeout = (id) => {
    clearedIds.push(id);
    timers.delete(id);
  };
  t.after(() => {
    global.setTimeout = realSetTimeout;
    global.clearTimeout = realClearTimeout;
  });

  const driver = createHooksDriver();
  const mod = loadRawModule('src/pages/OptimizationPage.tsx', {
    'react-router-dom': { useNavigate: () => () => {}, useParams: () => ({ sessionId: 'sess-copy' }) },
    recharts: {},
    '../utils/apiClient': {
      fetchOptimizeResults: async () => ({}),
      fetchOptimizeHistory: async () => [],
      runOptimizeDimension: async () => ({}),
      ApiRequestError: class ApiRequestError extends Error {},
    },
    '../utils/clipboard': { copyText: (_text, onOk) => onOk() },
    '../utils/formatDuration': { formatDurationSecs: String },
    '../i18n': { useI18n: () => ({ t: (k) => k }), useLocaleTag: () => 'en-US' },
    '../utils/accuracyAttribution': { fixLocusDiverges: () => false, fixLocusLabel: (v) => v },
    '../utils/richText': { RichText: ({ children }) => children },
    '../components/TokenFlameChart': { __esModule: true, default: () => null },
  }, driver);

  const makeIssue = (symptom) => ({
    symptom,
    defectType: 'tool_misuse',
    rootCause: [{ role: '主因', object: 'Skill' }],
    fixLocus: 'Skill',
    confidence: '高',
    optimizable: true,
    recovered: false,
    at: 'step 1',
    detail: 'detail',
    verify: 'verify',
    fix: 'fix',
  });

  // Walk down OptimizationPage -> SessionAnalysisView -> AnalysisView -> AccuracySection -> IssueTable.
  const AnalysisComp = driver.render(mod.OptimizationPage).element.type;
  driver.slots.length = 0;
  driver.render(AnalysisComp, { sessionId: 'sess-copy' });
  const threeIssues = [makeIssue('issue-0'), makeIssue('issue-1'), makeIssue('issue-2')];
  driver.slots[0].setter({
    extraction: { final_answer: 'a' },
    failures: [],
    issues: threeIssues,
    perf: null,
    perf_issues: null,
    cost: null,
    cost_waste: null,
    summary: null,
  });
  driver.slots[1].setter({
    summary: 'done',
    perf: 'done',
    perfIssues: 'done',
    cost: 'done',
    costWaste: 'done',
    accuracy: 'done',
  });
  driver.slots[2].setter(false);

  const analysisTree = driver.render(AnalysisComp, { sessionId: 'sess-copy' }).element;
  const analysisViewEl = findElement(analysisTree, (el) => typeof el.type === 'function' && el.type.name === 'AnalysisView');
  const viewDriver = createSubDriver();
  // Switch AnalysisView to accuracy tab.
  let viewTree = viewDriver.render(analysisViewEl.type, analysisViewEl.props).element;
  const accTab = collectElements(viewTree).find((el) => el.props?.role === 'tab');
  accTab.props.onClick();
  viewTree = viewDriver.render(analysisViewEl.type, analysisViewEl.props).element;

  const accSecEl = findElement(viewTree, (el) => typeof el.type === 'function' && el.type.name === 'AccuracySection');
  const accDriver = createSubDriver();
  const accTree = accDriver.render(accSecEl.type, { issues: threeIssues, failures: [] }).element;
  const issueTableEl = findElement(accTree, (el) => typeof el.type === 'function' && el.type.name === 'IssueTable');
  assert.ok(issueTableEl);

  const tableDriver = createSubDriver();
  let tableRender = tableDriver.render(issueTableEl.type, { issues: threeIssues });
  tableRender.effects[0]();
  assert.equal(tableDriver.slots[0].value, 0, 'IssueTable opens row 0 initially');

  // Expand row 2 (index 2).
  const rows = collectElements(tableRender.element).filter((el) => el.type === 'tr' && typeof el.props?.onClick === 'function');
  rows[2].props.onClick();
  assert.equal(tableDriver.slots[0].value, 2);

  // Replace dataset with a single new issue after reanalysis: open must reset to 0 instead of staying out-of-bounds 2.
  const oneIssue = [makeIssue('reanalyzed-only-issue')];
  tableRender = tableDriver.render(issueTableEl.type, { issues: oneIssue });
  tableRender.effects[0]();
  assert.equal(tableDriver.slots[0].value, 0, 'replacing issues dataset must reset out-of-bounds open index to 0');

  // Verify CopyBtn replaces prior timer on rapid re-copy and clears active timer on unmount.
  tableRender = tableDriver.render(issueTableEl.type, { issues: oneIssue });
  const copyBtnEl = findElement(tableRender.element, (el) => typeof el.type === 'function' && el.type.name === 'CopyBtn');
  assert.ok(copyBtnEl);

  const copyDriver = createSubDriver();
  let copyRender = copyDriver.render(copyBtnEl.type, copyBtnEl.props);
  const unmountCopy = copyRender.effects[0]();

  copyRender.element.props.onClick({ stopPropagation: () => {} });
  assert.equal(copyDriver.slots[0].value, true);
  assert.equal(timers.size, 1);

  // Second rapid click before 2000ms elapses must cancel timer #1 and schedule timer #2.
  copyRender = copyDriver.render(copyBtnEl.type, copyBtnEl.props);
  copyRender.element.props.onClick({ stopPropagation: () => {} });
  assert.deepEqual(clearedIds, [1], 'rapid second copy must clear the prior pending timer');
  assert.equal(timers.size, 1);
  assert.equal(timers.has(2), true);

  // Unmounting CopyBtn while timer #2 is pending must clear timer #2 so setDone never runs post-unmount.
  unmountCopy();
  assert.deepEqual(clearedIds, [1, 2], 'unmount must clear active CopyBtn reset timer');
  assert.equal(timers.size, 0);
});

test('TokenFlameChart WasteTable: legacy cost_waste payload without items array does not crash', () => {
  const driver = createHooksDriver();
  const mod = loadRawModule('src/components/TokenFlameChart.tsx', {
    '../types/optimization': {},
    '../utils/clipboard': { copyText: () => {} },
    '../i18n': { useI18n: () => ({ t: (k, p) => (p ? `${k}:${JSON.stringify(p)}` : k) }) },
  }, driver);

  const FlameChart = mod.default;
  const chartTree = driver.render(FlameChart, {
    cost: {
      total_events: 1,
      total_chars: 10,
      calls: [{
        step_id: 1,
        time: '00:00',
        label: 'step1',
        system_prompt: 10,
        skill_definitions: 0,
        tool_definitions: 0,
        user_messages: 10,
        assistant_messages: 5,
        tool_results: 0,
        injected_context: 0,
        output_tokens: 5,
      }],
    },
    waste: { considered: 2 },
    wasteState: 'done',
  }).element;

  const wasteTableEl = findElement(
    chartTree,
    (el) => typeof el.type === 'function' && el.type.name === 'WasteTable',
  );
  assert.ok(wasteTableEl, 'TokenFlameChart must render WasteTable');

  const wasteDriver = createSubDriver();
  let wasteTree;
  assert.doesNotThrow(() => {
    wasteTree = wasteDriver.render(wasteTableEl.type, wasteTableEl.props).element;
  });
  assert.ok(
    elementText(wasteTree).join('').includes('flame.waste.noWasteFound'),
    'missing waste.items must fall back to empty waste table state instead of throwing',
  );
});
