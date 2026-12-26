const assert = require('node:assert/strict');
const { join } = require('node:path');
const { readFileSync } = require('node:fs');
const test = require('node:test');

// Pins the token-savings page's selected-session CSV export (#5589): users
// pick the sessions they are comparing with per-row / select-all checkboxes
// and download just those rows through the page's existing CSV path, while
// the complete export keeps working. The subset must follow displayed row
// order, come only from the loaded snapshot (never another request), reset
// when a new successful query replaces the snapshot, stay keyed by session
// id across detail expansion, and both export controls must stay disabled
// while querying, after an error or without their applicable rows.
//
// The dashboard has no component-test harness, so — like the token-savings
// failed-query suite — these tests transpile the real page with the
// dashboard's babel toolchain and drive it against a hooks driver with
// deferred fetch stubs. Effects are replayed with React-style dependency
// comparison so a re-render alone cannot clear the selection.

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
  const effectDeps = [];
  const effectCleanups = [];
  const pendingEffects = [];
  const driver = {
    slots,
    render(Component, props = {}) {
      driver._cursor = 0;
      driver._effectCursor = 0;
      driver._callbacks = [];
      const element = Component(props);
      return { element, callbacks: driver._callbacks };
    },
    // React runs an effect only when its dependency identity changed; the
    // selection reset must key on the sessions snapshot, not every render.
    flushEffects() {
      const due = pendingEffects.splice(0);
      for (const { index, fn } of due) {
        if (typeof effectCleanups[index] === 'function') {
          effectCleanups[index]();
          effectCleanups[index] = undefined;
        }
        const cleanup = fn();
        if (typeof cleanup === 'function') {
          effectCleanups[index] = cleanup;
        }
      }
      return due.length;
    },
    unmount() {
      for (let index = 0; index < effectCleanups.length; index += 1) {
        if (typeof effectCleanups[index] === 'function') {
          effectCleanups[index]();
          effectCleanups[index] = undefined;
        }
      }
    },
    resetEffectDeps() {
      effectDeps.length = 0;
    },
    useState(initial) {
      const slot = slots[driver._cursor] ?? {
        value: typeof initial === 'function' ? initial() : initial,
      };
      slots[driver._cursor] = slot;
      if (!slot.setter) {
        slot.setter = (update) => {
          slot.value = typeof update === 'function'
            ? update(slot.value)
            : update;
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
      // Effects are identified by their call order within a render.
      const index = driver._effectCursor;
      driver._effectCursor += 1;
      const prev = effectDeps[index];
      const changed = !prev
        || !deps
        || prev.length !== deps.length
        || deps.some((d, i) => d !== prev[i]);
      effectDeps[index] = deps;
      if (changed) pendingEffects.push({ index, fn });
    },
    useCallback(fn) {
      driver._callbacks.push(fn);
      return fn;
    },
    useMemo(factory) {
      return factory();
    },
  };
  return driver;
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

const componentStub = (name) => ({ [name]: () => null });


// The viewer renders savings rates through the shared src/utils/savings.ts;
// transpiled from source so the page still runs the real formula rather than a
// hand-written stand-in.
const savingsModule = (() => {
  const module = { exports: {} };
  const fn = new Function('require', 'module', 'exports', transpile('src/utils/savings.ts'));
  fn(
    (name) => {
      throw new Error(`savings must not require anything at runtime: ${name}`);
    },
    module,
    module.exports,
  );
  return module.exports;
})();

function loadPageModule(relativePath, moduleStubs, hooks) {
  const code = transpile(relativePath);
  const module = { exports: {} };
  const reactStub = {
    __esModule: true,
    default: { createElement: (type, props, ...children) => ({ type, props, children }), ...hooks },
    createElement: (type, props, ...children) => ({ type, props, children }),
    ...hooks,
  };
  const requireStub = (name) => {
    if (name === 'react') return reactStub;
    if (moduleStubs[name]) return moduleStubs[name];
    if (name === './savings') return savingsModule;
    if (name === '../utils/savingsSort') return loadPageModule('src/utils/savingsSort.ts', moduleStubs, hooks);
    throw new Error(`unexpected require from ${relativePath}: ${name}`);
  };
  const fn = new Function('require', 'module', 'exports', code);
  fn(requireStub, module, module.exports);
  return module.exports;
}

/** Yield every element in the stub element tree, descending into fragments. */
function* walk(node) {
  if (!node || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const child of node) yield* walk(child);
    return;
  }
  if (typeof node.type === 'string' || typeof node.type === 'function') {
    yield node;
  }
  yield* walk(node.children);
}

const textOf = (node) =>
  [...walk(node)]
    .flatMap((el) => (Array.isArray(el.children) ? el.children : []))
    .filter((child) => typeof child === 'string')
    .join('');

const findAll = (node, predicate) => [...walk(node)].filter(predicate);

const findButtonByText = (node, text) =>
  findAll(node, (el) => el.type === 'button' && textOf(el).includes(text))[0];

const findSessionRow = (node, sessionId) =>
  findAll(node, (el) => typeof el.type === 'function' && el.type.name === 'SessionRow'
    && el.props && el.props.session && el.props.session.session_id === sessionId)[0];

function makeHarness(searchQuery = '') {
  const { calls, stubs } = deferredFetchStubs([
    'fetchTokenSavings',
    'fetchAgentNames',
  ]);
  const driver = createHooksDriver();
  const downloads = [];
  // The transpiled module resolves react hooks through one stub; dispatch
  // them to whichever component is rendering so a SessionRow rendered in
  // isolation keeps its own expansion state out of the page's slots.
  const harness = { currentDriver: driver, rowDrivers: new Map() };
  const hooks = {
    useState: (...args) => harness.currentDriver.useState(...args),
    useRef: (...args) => harness.currentDriver.useRef(...args),
    useEffect: (...args) => harness.currentDriver.useEffect(...args),
    useCallback: (...args) => harness.currentDriver.useCallback(...args),
    useMemo: (...args) => harness.currentDriver.useMemo(...args),
  };
  const moduleStubs = {
    'react-router-dom': {
      useSearchParams: () => [new URLSearchParams(searchQuery), () => undefined],
    },
    recharts: {
      ...componentStub('PieChart'), ...componentStub('Pie'), ...componentStub('Cell'),
      ...componentStub('ResponsiveContainer'),
    },
    '../utils/apiClient': { ...stubs },
    '../utils/savings': savingsModule,
    '../utils/optimizationStrategies': (() => {
      const module = { exports: {} };
      const code = transpile('src/utils/optimizationStrategies.ts');
      new Function('require', 'module', 'exports', code)((name) => {
        throw new Error(`optimization strategies must not require anything at runtime: ${name}`);
      }, module, module.exports);
      return module.exports;
    })(),
    '../utils/savingsCsv': { downloadSavingsCsv: (rows) => downloads.push(rows) },
    '../components/DateTimePicker': componentStub('DateTimePicker'),
    '../components/SessionIdHelp': componentStub('SessionIdHelp'),
    '../components/CopyButton': componentStub('CopyButton'),
    '../i18n': {
      useI18n: () => ({ t: (key) => key }),
      useLocaleTag: () => 'en',
    },
  };
  const pageModule = loadPageModule('src/pages/TokenSavingsPage.tsx', moduleStubs, hooks);
  const page = pageModule.TokenSavingsPage;
  assert.equal(typeof page, 'function', 'TokenSavingsPage must be a component');
  const rendered = driver.render(page);
  const handleQuery = rendered.callbacks.find(
    (cb) => String(cb).includes('fetchTokenSavings'),
  );
  assert.ok(handleQuery, 'the page must expose its query callback');
  Object.assign(harness, {
    calls, driver, page, handleQuery, downloads,
    render: () => {
      harness.currentDriver = driver;
      return driver.render(page).element;
    },
  });
  return harness;
}

/**
 * Render and replay post-commit effects until stable — React commits a
 * render, then runs its effects, so no interaction can ever land between a
 * render and its effects (a pending snapshot-reset effect must not fire
 * after a user click, only after the query that queued it).
 */
function commit(harness) {
  let tree = harness.render();
  for (let guard = 0; guard < 5 && harness.driver.flushEffects() > 0; guard += 1) {
    tree = harness.render();
  }
  return tree;
}

/** Resolve one successful handleQuery fetch, then commit it. */
async function resolveQuery(harness, index, payload) {
  harness.calls.fetchTokenSavings[index].resolve(payload);
  await settle();
  await settle();
  return commit(harness);
}

/** Reject one failed handleQuery fetch, then commit it. */
async function rejectQuery(harness, index, message) {
  harness.calls.fetchTokenSavings[index].reject(new Error(message));
  await settle();
  await settle();
  return commit(harness);
}

/**
 * Render a SessionRow against a per-row hooks driver (so its expansion state
 * survives re-renders, like a mounted row) and return its element tree.
 */
function renderSessionRow(harness, tree, sessionId) {
  const element = findSessionRow(tree, sessionId);
  assert.ok(element, `session row ${sessionId} must be rendered`);
  let rowDriver = harness.rowDrivers.get(sessionId);
  if (!rowDriver) {
    rowDriver = createHooksDriver();
    harness.rowDrivers.set(sessionId, rowDriver);
  }
  harness.currentDriver = rowDriver;
  const rowTree = rowDriver.render(element.type, element.props).element;
  harness.currentDriver = harness.driver;
  return { element, tree: rowTree, rowDriver };
}

const summary = {
  total_input_tokens: 9000,
  total_output_tokens: 3000,
  total_tokens: 12000,
  baseline_tokens: 20000,
  total_saved_tokens: 6000,
  total_compounded_saved: 6000,
  savings_rate: 0.3,
  compounded_savings_rate: 0.3,
  total_tool_saved: 3600,
  total_mcp_saved: 2400,
  total_compounded_tool_saved: 3600,
  total_compounded_mcp_saved: 2400,
};

const sessionOf = (id, agent) => ({
  session_id: id,
  agent_name: agent,
  total_input_tokens: 3000,
  total_output_tokens: 1000,
  total_tokens: 4000,
  baseline_tokens: 6666,
  saved_tokens: 2000,
  compounded_saved: 2000,
  savings_rate: 0.3,
  compounded_savings_rate: 0.3,
  optimization_items: [],
});

const rangeWithSessions = (...sessions) => ({
  stats_available: true,
  summary,
  sessions,
  optimization_tips: [],
});

const idsOf = (rows) => rows.map((row) => row.session_id);

test('selecting rows exports only the chosen sessions in displayed order, without new requests', async () => {
  const harness = makeHarness();
  const first = harness.handleQuery();

  // No export controls before any query completed.
  let tree = harness.render();
  assert.ok(!findButtonByText(tree, 'ts.exportCsv'), 'no export button before the first query');

  tree = await resolveQuery(harness, 0, rangeWithSessions(
    sessionOf('sess-A', 'agent-A'),
    sessionOf('sess-B', 'agent-B'),
    sessionOf('sess-C', 'agent-C'),
  ));
  await first;
  await settle();
  tree = commit(harness);

  const exportAll = findButtonByText(tree, 'ts.exportCsv');
  const exportSelected = findButtonByText(tree, 'ts.exportSelectedCsv');
  assert.ok(exportAll, 'the complete export button must render');
  assert.ok(exportSelected, 'the selected export button must render');
  assert.equal(exportSelected.props.disabled, true, 'selected export disabled while nothing is selected');

  // Click the checkboxes in an order that differs from the displayed one.
  for (const id of ['sess-C', 'sess-A']) {
    const { tree: rowTree } = renderSessionRow(harness, tree, id);
    const checkbox = findAll(rowTree, (el) => el.type === 'input' && el.props.type === 'checkbox')[0];
    assert.ok(checkbox, `row ${id} must render a checkbox`);
    const stopPropagation = [];
    checkbox.props.onClick({ stopPropagation: () => stopPropagation.push(true) });
    checkbox.props.onChange();
    assert.deepEqual(stopPropagation, [true], 'the row checkbox must stop click propagation');
    tree = commit(harness);
  }

  // Selection is keyed by id: only the two chosen rows are selected.
  assert.equal(findSessionRow(tree, 'sess-A').props.selected, true);
  assert.equal(findSessionRow(tree, 'sess-B').props.selected, false);
  assert.equal(findSessionRow(tree, 'sess-C').props.selected, true);
  assert.notEqual(findButtonByText(tree, 'ts.exportSelectedCsv').props.disabled, true);

  // Selected export keeps displayed order, complete export keeps every row.
  findButtonByText(tree, 'ts.exportSelectedCsv').props.onClick();
  findButtonByText(tree, 'ts.exportCsv').props.onClick();
  assert.deepEqual(idsOf(harness.downloads[0]), ['sess-A', 'sess-C']);
  assert.deepEqual(idsOf(harness.downloads[1]), ['sess-A', 'sess-B', 'sess-C']);

  // The subset export is served from the loaded snapshot only.
  assert.equal(harness.calls.fetchTokenSavings.length, 1, 'selection must not trigger requests');
});

test('the select-all checkbox selects, keeps and clears every session', async () => {
  const harness = makeHarness();
  const first = harness.handleQuery();
  let tree = await resolveQuery(harness, 0, rangeWithSessions(
    sessionOf('sess-A', 'agent-A'),
    sessionOf('sess-B', 'agent-B'),
    sessionOf('sess-C', 'agent-C'),
  ));
  await first;
  await settle();
  tree = commit(harness);

  const headerCheckbox = () => findAll(tree, (el) => el.type === 'input' && el.props.type === 'checkbox'
    && el.props['aria-label'] === 'ts.selectAllSessions')[0];
  assert.ok(headerCheckbox(), 'the header must render the select-all checkbox');
  assert.equal(headerCheckbox().props.checked, false, 'nothing selected initially');

  headerCheckbox().props.onChange();
  tree = commit(harness);
  for (const id of ['sess-A', 'sess-B', 'sess-C']) {
    assert.equal(findSessionRow(tree, id).props.selected, true, `select-all must select ${id}`);
  }
  assert.equal(headerCheckbox().props.checked, true);

  // Deselecting one row drops the select-all state but keeps the others.
  const { tree: rowB } = renderSessionRow(harness, tree, 'sess-B');
  findAll(rowB, (el) => el.type === 'input' && el.props.type === 'checkbox')[0].props.onChange();
  tree = commit(harness);
  assert.equal(findSessionRow(tree, 'sess-B').props.selected, false);
  assert.equal(findSessionRow(tree, 'sess-A').props.selected, true);
  assert.equal(headerCheckbox().props.checked, false, 'partial selection must uncheck select-all');

  // From partial, select-all reselects everything; clicking again clears all.
  headerCheckbox().props.onChange();
  tree = commit(harness);
  assert.equal(findSessionRow(tree, 'sess-B').props.selected, true);
  headerCheckbox().props.onChange();
  tree = commit(harness);
  for (const id of ['sess-A', 'sess-B', 'sess-C']) {
    assert.equal(findSessionRow(tree, id).props.selected, false, `clear-all must drop ${id}`);
  }
  assert.equal(
    findButtonByText(tree, 'ts.exportSelectedCsv').props.disabled,
    true,
    'selected export disabled once the selection is cleared',
  );
});

test('a new successful query resets the selection', async () => {
  const harness = makeHarness();
  const first = harness.handleQuery();
  await resolveQuery(harness, 0, rangeWithSessions(
    sessionOf('sess-A', 'agent-A'),
    sessionOf('sess-B', 'agent-B'),
  ));
  await first;
  await settle();

  let tree = harness.render();
  const { tree: rowA } = renderSessionRow(harness, tree, 'sess-A');
  findAll(rowA, (el) => el.type === 'input' && el.props.type === 'checkbox')[0].props.onChange();
  tree = commit(harness);
  assert.equal(findSessionRow(tree, 'sess-A').props.selected, true);

  // A newer successful query replaces the snapshot: selection must reset.
  const second = harness.handleQuery();
  tree = await resolveQuery(harness, 1, rangeWithSessions(sessionOf('sess-D', 'agent-D')));
  await second;
  await settle();
  tree = commit(harness);
  assert.equal(findSessionRow(tree, 'sess-D').props.selected, false);
  assert.equal(
    findButtonByText(tree, 'ts.exportSelectedCsv').props.disabled,
    true,
    'the reset selection must disable the selected export',
  );
  const exportAll = findButtonByText(tree, 'ts.exportCsv');
  assert.notEqual(exportAll.props.disabled, true, 'complete export still works after reset');
});

test('summary cards require a successful query, including when totals are zero', async () => {
  const harness = makeHarness();
  const showActualConsumption = (tree) => findAll(tree, (el) =>
    el.type === 'div' && el.children.some((child) =>
      child?.type === 'p' && child.children.includes('ts.actualConsumption')));
  const first = harness.handleQuery();
  let tree = await rejectQuery(harness, 0, 'HTTP 500');
  await first;
  assert.ok(textOf(tree).includes('HTTP 500'));
  for (const title of ['ts.actualConsumption', 'ts.savedTokens', 'ts.savingsRate']) {
    assert.ok(!findAll(tree, (el) => el.type === 'p' && el.children.includes(title)).length,
      `${title} must wait for a response`);
  }
  assert.equal(findButtonByText(tree, 'ts.exportCsv').props.disabled, true);
  assert.equal(findButtonByText(tree, 'ts.exportSelectedCsv').props.disabled, true);

  const retry = harness.handleQuery();
  tree = await resolveQuery(harness, 1, {
    ...rangeWithSessions(),
    summary: Object.fromEntries(Object.keys(summary).map((key) => [key, 0])),
  });
  await retry;
  assert.ok(!textOf(tree).includes('HTTP 500'));
  assert.match(textOf(showActualConsumption(tree)), /ts\.actualConsumption0/);
  assert.equal(findButtonByText(tree, 'ts.exportCsv').props.disabled, true);

  const later = harness.handleQuery();
  tree = await rejectQuery(harness, 2, 'HTTP 503');
  await later;
  assert.ok(textOf(tree).includes('HTTP 503'));
  assert.match(textOf(showActualConsumption(tree)), /ts\.actualConsumption0/);
  assert.equal(findButtonByText(tree, 'ts.exportCsv').props.disabled, true);
});

test('both export controls are gated on querying, errors and empty results', async () => {
  const harness = makeHarness();

  // While a query is pending the results section (and its controls) is hidden.
  const first = harness.handleQuery();
  let tree = harness.render();
  assert.ok(!findButtonByText(tree, 'ts.exportCsv'), 'no export controls while querying');
  tree = await resolveQuery(harness, 0, rangeWithSessions());
  await first;
  await settle();
  tree = commit(harness);

  // Empty results: both controls render disabled.
  let exportAll = findButtonByText(tree, 'ts.exportCsv');
  let exportSelected = findButtonByText(tree, 'ts.exportSelectedCsv');
  assert.equal(exportAll.props.disabled, true, 'complete export disabled without sessions');
  assert.equal(exportSelected.props.disabled, true, 'selected export disabled without sessions');

  // A failed query must keep the controls disabled under the error banner.
  const second = harness.handleQuery();
  tree = await rejectQuery(harness, 1, 'boom');
  await second;
  await settle();
  tree = commit(harness);
  exportAll = findButtonByText(tree, 'ts.exportCsv');
  exportSelected = findButtonByText(tree, 'ts.exportSelectedCsv');
  assert.ok(exportAll, 'the table controls must render after the error settles');
  assert.equal(exportAll.props.disabled, true, 'complete export disabled after a query error');
  assert.equal(exportSelected.props.disabled, true, 'selected export disabled after a query error');
});

test('checkbox clicks preserve row expansion', async () => {
  const harness = makeHarness();
  const first = harness.handleQuery();
  let tree = await resolveQuery(harness, 0, rangeWithSessions(sessionOf('sess-A', 'agent-A')));
  await first;
  await settle();
  tree = commit(harness);

  // Expand the row by clicking it, like a user investigating a session.
  const expandedDetail = (rowTree) =>
    findAll(rowTree, (el) => el.type === 'td' && el.props && el.props.colSpan === 7).length;
  let row = renderSessionRow(harness, tree, 'sess-A');
  const clickableRow = findAll(row.tree, (el) => el.type === 'tr' && el.props && typeof el.props.onClick === 'function')[0];
  clickableRow.props.onClick();
  row.rowDriver.flushEffects();
  row = renderSessionRow(harness, tree, 'sess-A');
  assert.equal(expandedDetail(row.tree), 1, 'the row must expand after the row click');

  // Clicking the checkbox must neither collapse it nor leak the click.
  const checkbox = findAll(row.tree, (el) => el.type === 'input' && el.props.type === 'checkbox')[0];
  let stopped = 0;
  checkbox.props.onClick({ stopPropagation: () => { stopped += 1; } });
  checkbox.props.onChange();
  row.rowDriver.flushEffects();
  const after = renderSessionRow(harness, tree, 'sess-A');
  assert.equal(expandedDetail(after.tree), 1, 'the row must stay expanded after the checkbox click');
  assert.equal(stopped, 1, 'the checkbox must swallow its own click');
  tree = commit(harness);
  assert.equal(findSessionRow(tree, 'sess-A').props.selected, true, 'the checkbox still selects');
});

test('source pin: the page wires selection, snapshot reset and disabled gates', () => {
  const source = readFileSync(join(process.cwd(), 'src/pages/TokenSavingsPage.tsx'), 'utf8');

  // Selection resets together with the snapshot replacement.
  const resetCall = source.indexOf('setSelectedSessionIds(new Set());');
  assert.ok(resetCall >= 0, 'the page must clear the selection');
  const effectEnd = source.indexOf('}, [sessions]);', resetCall);
  assert.ok(effectEnd > resetCall, 'the reset must be an effect keyed on the sessions snapshot');
  assert.equal(
    source.slice(resetCall, effectEnd).replace(/\s+/g, ' ').trim(),
    'setSelectedSessionIds(new Set());',
    'the snapshot effect must only clear the selection',
  );

  // The row checkbox must not toggle the row expansion.
  assert.ok(
    /type="checkbox"[\s\S]{0,400}onClick=\{\(e\) => e\.stopPropagation\(\)\}/.test(source),
    'the row checkbox must stop click propagation',
  );

  // The subset export reads only the loaded snapshot and its own gate.
  assert.ok(
    source.includes('onClick={() => downloadSavingsCsv(selectedSessions)}'),
    'the selected export must reuse the CSV download with the filtered snapshot',
  );
  assert.ok(
    source.includes('disabled={loading || !!error || selectedSessions.length === 0}'),
    'the selected export must be disabled while querying, on error or with nothing selected',
  );
  assert.ok(
    source.includes('disabled={loading || !!error || sessions.length === 0}'),
    'the complete export keeps its existing gate',
  );
});

test('agent dropdown reloads on range changes, ignores stale replies, and keeps selected agent', async () => {
  const initStart = 1_700_000_000_000;
  const initEnd = 1_700_086_400_000;
  const histStart = 1_699_000_000_000;
  const harness = makeHarness(`start=${initStart}&end=${initEnd}&agent=pinned-agent`);

  let tree = commit(harness);
  assert.equal(harness.calls.fetchAgentNames.length, 1);
  assert.deepEqual(
    harness.calls.fetchAgentNames[0].args,
    [initStart * 1_000_000, initEnd * 1_000_000],
    'initial agent fetch must use the selected startMs..endMs range rather than a hardcoded 7-day window',
  );
  harness.calls.fetchAgentNames[0].resolve(['claude', 'codex']);
  await settle();
  tree = commit(harness);

  const optionValues = (node) =>
    findAll(node, (el) => el.type === 'option').map((el) => el.props.value);
  assert.deepEqual(
    optionValues(tree),
    ['', 'pinned-agent', 'claude', 'codex'],
    'deep-linked or selected agent absent from the range list stays visible in the dropdown',
  );

  // Move startMs to an older historical range; debounce coalesces rapid
  // edits before firing, then out-of-order replies still drop cleanly.
  const pickers = findAll(
    tree,
    (el) => typeof el.type === 'function' && el.type.name === 'DateTimePicker',
  );
  const startPicker = pickers.find((p) => p.props.label === 'common.startTime');
  assert.ok(startPicker);
  startPicker.props.onChange(histStart);
  tree = commit(harness);
  assert.equal(
    harness.calls.fetchAgentNames.length,
    1,
    'range edits must debounce before firing /api/agent-names',
  );

  // Coalesce a burst change within the debounce window into a single fetch.
  const midStart = histStart - 60_000;
  const startPickerMid = findAll(
    tree,
    (el) => typeof el.type === 'function' && el.type.name === 'DateTimePicker',
  ).find((p) => p.props.label === 'common.startTime');
  assert.ok(startPickerMid);
  startPickerMid.props.onChange(midStart);
  tree = commit(harness);
  assert.equal(harness.calls.fetchAgentNames.length, 1);

  await new Promise((r) => setTimeout(r, 240));
  assert.equal(harness.calls.fetchAgentNames.length, 2);
  assert.deepEqual(harness.calls.fetchAgentNames[1].args, [
    midStart * 1_000_000,
    initEnd * 1_000_000,
  ]);

  const newerStart = histStart + 3_600_000;
  const startPicker2 = findAll(
    tree,
    (el) => typeof el.type === 'function' && el.type.name === 'DateTimePicker',
  ).find((p) => p.props.label === 'common.startTime');
  assert.ok(startPicker2);
  startPicker2.props.onChange(newerStart);
  tree = commit(harness);
  await new Promise((r) => setTimeout(r, 240));
  assert.equal(harness.calls.fetchAgentNames.length, 3);

  harness.calls.fetchAgentNames[2].resolve(['gemini']);
  await settle();
  harness.calls.fetchAgentNames[1].resolve(['stale-hist-agent']);
  await settle();
  tree = commit(harness);

  assert.deepEqual(
    optionValues(tree),
    ['', 'pinned-agent', 'gemini'],
    'superseded historical fetchAgentNames response must not overwrite newer range options',
  );
});

test('out-of-order fetchTokenSavings responses drop stale data and abort superseded requests', async () => {
  const harness = makeHarness();
  try {
    commit(harness);

    const first = harness.handleQuery();
    const second = harness.handleQuery();

    assert.equal(harness.calls.fetchTokenSavings.length, 2);
    const firstOptions = harness.calls.fetchTokenSavings[0].args[3];
    const secondOptions = harness.calls.fetchTokenSavings[1].args[3];
    assert.ok(firstOptions && firstOptions.signal instanceof AbortSignal);
    assert.ok(secondOptions && secondOptions.signal instanceof AbortSignal);
    assert.equal(firstOptions.signal.aborted, true, 'starting a newer query must abort the prior signal');
    assert.equal(secondOptions.signal.aborted, false, 'the active query signal must stay active');

    let tree = await resolveQuery(harness, 1, rangeWithSessions(sessionOf('sess-new', 'agent-new')));
    await second;
    assert.ok(findSessionRow(tree, 'sess-new'), 'newer query results must render');

    tree = await resolveQuery(harness, 0, rangeWithSessions(sessionOf('sess-stale', 'agent-stale')));
    await first;
    assert.ok(findSessionRow(tree, 'sess-new'), 'newer query snapshot must stay on screen');
    assert.ok(!findSessionRow(tree, 'sess-stale'), 'stale query response must be dropped');
  } finally {
    harness.driver.unmount();
  }
});

test('stale query failures neither clear newer loading state nor overwrite newer data with an error', async () => {
  const harness = makeHarness();
  try {
    commit(harness);

    // Case 1: stale query rejects while the newer query is still in flight.
    const first = harness.handleQuery();
    const second = harness.handleQuery();

    let tree = await rejectQuery(harness, 0, 'stale timeout');
    await first;
    assert.ok(!textOf(tree).includes('stale timeout'), 'stale failure must not surface an error banner');
    assert.ok(findButtonByText(tree, 'common.querying'), 'stale failure must not clear newer loading state');
    assert.equal(findButtonByText(tree, 'common.querying').props.disabled, true);
    assert.ok(!findButtonByText(tree, 'ts.exportCsv'), 'results stay hidden while the newer query is loading');

    tree = await resolveQuery(harness, 1, rangeWithSessions(sessionOf('sess-fresh', 'agent-fresh')));
    await second;
    assert.ok(findSessionRow(tree, 'sess-fresh'), 'newer query must complete cleanly after stale failure');
    assert.ok(findButtonByText(tree, 'common.query'), 'loading must settle once the newer query completes');
    assert.ok(!textOf(tree).includes('stale timeout'));

    // Case 2: stale query rejects after the newer query has already succeeded.
    const third = harness.handleQuery();
    const fourth = harness.handleQuery();

    tree = await resolveQuery(harness, 3, rangeWithSessions(sessionOf('sess-latest', 'agent-latest')));
    await fourth;
    assert.ok(findSessionRow(tree, 'sess-latest'));

    tree = await rejectQuery(harness, 2, 'late stale failure');
    await third;
    assert.ok(findSessionRow(tree, 'sess-latest'), 'newer snapshot must remain intact after late stale error');
    assert.ok(!textOf(tree).includes('late stale failure'), 'late stale error must not render an error banner');
    assert.notEqual(
      findButtonByText(tree, 'ts.exportCsv').props.disabled,
      true,
      'export must remain enabled when only a superseded query failed',
    );
  } finally {
    harness.driver.unmount();
  }
});

test('unmounting aborts an in-flight query and ignores its late settlement', async () => {
  const resolveHarness = makeHarness();
  commit(resolveHarness);
  const pendingResolve = resolveHarness.handleQuery();
  const resolveSignal = resolveHarness.calls.fetchTokenSavings[0].args[3].signal;
  assert.equal(resolveSignal.aborted, false);

  resolveHarness.driver.unmount();
  assert.equal(resolveSignal.aborted, true, 'unmount must abort the active query signal');

  resolveHarness.calls.fetchTokenSavings[0].resolve(
    rangeWithSessions(sessionOf('sess-late', 'agent-late')),
  );
  await pendingResolve;
  await settle();
  const resolveTree = resolveHarness.render();
  assert.ok(!findSessionRow(resolveTree, 'sess-late'), 'late response after unmount must not write sessions');
  assert.ok(
    findButtonByText(resolveTree, 'common.querying'),
    'late response after unmount must not call setLoading(false)',
  );

  const rejectHarness = makeHarness();
  commit(rejectHarness);
  const pendingReject = rejectHarness.handleQuery();
  const rejectSignal = rejectHarness.calls.fetchTokenSavings[0].args[3].signal;
  assert.equal(rejectSignal.aborted, false);

  rejectHarness.driver.unmount();
  assert.equal(rejectSignal.aborted, true, 'unmount must abort the active query signal');

  rejectHarness.calls.fetchTokenSavings[0].reject(new Error('post-unmount failure'));
  await pendingReject;
  await settle();
  const rejectTree = rejectHarness.render();
  assert.ok(!textOf(rejectTree).includes('post-unmount failure'), 'late rejection after unmount must not set error');
  assert.ok(
    findButtonByText(rejectTree, 'common.querying'),
    'late rejection after unmount must not call setLoading(false)',
  );
});

test('StrictMode mount cleanup remount cleanly re-issues the deep-link auto-query', async () => {
  const harness = makeHarness('session_id=sess-deep');
  try {
    commit(harness);
    assert.equal(harness.calls.fetchTokenSavings.length, 1, 'initial mount must issue auto-query');
    const firstSignal = harness.calls.fetchTokenSavings[0].args[3].signal;
    assert.equal(firstSignal.aborted, false);

    harness.driver.unmount();
    assert.equal(firstSignal.aborted, true, 'StrictMode cleanup must abort the first mount query');
    harness.driver.resetEffectDeps();
    commit(harness);

    assert.equal(
      harness.calls.fetchTokenSavings.length,
      2,
      'StrictMode remount must re-issue the deep-link auto-query',
    );
    const secondSignal = harness.calls.fetchTokenSavings[1].args[3].signal;
    assert.equal(secondSignal.aborted, false);

    let tree = await resolveQuery(harness, 0, rangeWithSessions(sessionOf('sess-stale', 'agent-old')));
    assert.ok(!findSessionRow(tree, 'sess-stale'));
    assert.ok(findButtonByText(tree, 'common.querying'));

    tree = await resolveQuery(harness, 1, rangeWithSessions(sessionOf('sess-deep', 'agent-new')));
    assert.ok(findSessionRow(tree, 'sess-deep'), 'remount auto-query must populate the deep-linked session');
    assert.ok(!findSessionRow(tree, 'sess-stale'));
  } finally {
    harness.driver.unmount();
  }
});

test('unknown backend optimization categories render safely in breakdown and detail rows', async () => {
  const harness = makeHarness();
  const makeItem = (id, category) => ({
    id,
    category,
    title: `Title for ${category}`,
    strategy: 'compress-response',
    strategy_label: 'Response Compression',
    before_tokens: 1000,
    after_tokens: 400,
    saved_tokens: 600,
    compounded_saved: 1200,
    compounding_turns: 2,
    compression_ratio: 60,
    explanation: 'Compressed payload',
    before_summary: '',
    after_summary: '',
    optimization_reason: '',
    before_text: null,
    after_text: null,
    diff_lines: [],
  });

  try {
    const first = harness.handleQuery();
    const tree = await resolveQuery(harness, 0, rangeWithSessions({
      ...sessionOf('sess-unknown-cat', 'agent-A'),
      optimization_items: [
        makeItem('opt-1', 'context_prune'),
        makeItem('opt-2', 'toString'),
      ],
    }));
    await first;

    const breakdownEl = findAll(
      tree,
      (el) => typeof el.type === 'function' && el.type.name === 'SavingsBreakdownPanel',
    )[0];
    assert.ok(breakdownEl, 'SavingsBreakdownPanel must render');
    const breakdownDriver = createHooksDriver();
    harness.currentDriver = breakdownDriver;
    const breakdownTree = breakdownDriver.render(breakdownEl.type, breakdownEl.props).element;
    harness.currentDriver = harness.driver;
    assert.ok(textOf(breakdownTree).includes('context_prune'));
    assert.ok(textOf(breakdownTree).includes('toString'));

    let row = renderSessionRow(harness, tree, 'sess-unknown-cat');
    const clickableRow = findAll(
      row.tree,
      (el) => el.type === 'tr' && el.props && typeof el.props.onClick === 'function',
    )[0];
    clickableRow.props.onClick();
    row.rowDriver.flushEffects();
    row = renderSessionRow(harness, tree, 'sess-unknown-cat');

    const optRows = findAll(
      row.tree,
      (el) => typeof el.type === 'function' && el.type.name === 'OptimizationTableRow',
    );
    assert.equal(optRows.length, 2, 'both unknown-category optimization rows must render');

    for (const [idx, expectedCategory] of ['context_prune', 'toString'].entries()) {
      const optDriver = createHooksDriver();
      harness.currentDriver = optDriver;
      const optTree = optDriver.render(optRows[idx].type, optRows[idx].props).element;
      harness.currentDriver = harness.driver;

      const badge = findAll(
        optTree,
        (el) => el.type === 'span' && textOf(el) === expectedCategory,
      )[0];
      assert.ok(badge, `OptimizationTableRow must render fallback label for ${expectedCategory}`);
      assert.ok(badge.props.className.includes('bg-gray-100'));
      assert.ok(badge.props.className.includes('text-gray-700'));
    }
  } finally {
    harness.driver.unmount();
  }
});

test('non-finite, negative, fractional, non-decimal, zero, overflowing, and inverted URL start/end params fall back safely', () => {
  const before = Date.now();
  for (const query of [
    'start=Infinity&end=-Infinity',
    'start=-1000&end=0',
    'start=NaN&end=1e309',
    'start=1e305&end=1e20',
    'start=1.0000001&end=2',
    'start=0x10&end=0x20',
    'start=1e3&end=1e6',
    'start=9223372036855&end=0.5',
    'start=1700086400000&end=1700000000000',
    'start=NaN&end=1000',
  ]) {
    const harness = makeHarness(query);
    try {
      const tree = commit(harness);
      const after = Date.now();

      const pickers = findAll(
        tree,
        (el) => typeof el.type === 'function' && el.type.name === 'DateTimePicker',
      );
      const startPicker = pickers.find((p) => p.props.label === 'common.startTime');
      const endPicker = pickers.find((p) => p.props.label === 'common.endTime');
      assert.ok(startPicker && endPicker, `DateTimePickers must render for ${query}`);

      const startVal = startPicker.props.value;
      const endVal = endPicker.props.value;
      assert.ok(Number.isFinite(startVal) && startVal > 0, `startMs must be finite positive for ${query}`);
      assert.ok(Number.isFinite(endVal) && endVal > 0, `endMs must be finite positive for ${query}`);
      assert.ok(startVal <= endVal, `startMs must not exceed endMs for ${query}`);
      assert.equal(endVal - startVal, 24 * 3600 * 1000, `fallback range must be 24h for ${query}`);
      assert.ok(endVal >= before && endVal <= after, `endMs must default to now for ${query}`);

      void harness.handleQuery();
      const [startNs, endNs] = harness.calls.fetchTokenSavings[0].args;
      assert.equal(startNs, startVal * 1_000_000);
      assert.equal(endNs, endVal * 1_000_000);
      assert.ok(Number.isFinite(startNs) && startNs > 0);
      assert.ok(Number.isFinite(endNs) && endNs > 0);
    } finally {
      harness.driver.unmount();
    }
  }

  // Valid start with invalid end keeps the valid start and defaults only end to now.
  const mixedBefore = Date.now();
  const mixedStart = 1_700_000_000_000;
  const mixed = makeHarness(`start=${mixedStart}&end=Infinity`);
  try {
    const tree = commit(mixed);
    const mixedAfter = Date.now();
    const pickers = findAll(
      tree,
      (el) => typeof el.type === 'function' && el.type.name === 'DateTimePicker',
    );
    const startPicker = pickers.find((p) => p.props.label === 'common.startTime');
    const endPicker = pickers.find((p) => p.props.label === 'common.endTime');
    assert.equal(startPicker.props.value, mixedStart);
    assert.ok(endPicker.props.value >= mixedBefore && endPicker.props.value <= mixedAfter);
  } finally {
    mixed.driver.unmount();
  }

  // Invalid start with a valid historical end anchors a 24h window ending at that timestamp.
  const pastEnd = 1_700_086_400_000;
  const pastOnlyEnd = makeHarness(`start=NaN&end=${pastEnd}`);
  try {
    const tree = commit(pastOnlyEnd);
    const pickers = findAll(
      tree,
      (el) => typeof el.type === 'function' && el.type.name === 'DateTimePicker',
    );
    const startPicker = pickers.find((p) => p.props.label === 'common.startTime');
    const endPicker = pickers.find((p) => p.props.label === 'common.endTime');
    assert.equal(endPicker.props.value, pastEnd);
    assert.equal(startPicker.props.value, pastEnd - 24 * 3600 * 1000);
    assert.ok(startPicker.props.value > 0 && startPicker.props.value <= endPicker.props.value);
  } finally {
    pastOnlyEnd.driver.unmount();
  }
});
