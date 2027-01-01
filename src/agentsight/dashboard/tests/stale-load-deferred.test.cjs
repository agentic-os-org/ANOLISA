const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');

// Behavioral companion to stale-load-regression.test.cjs: the source-ordering
// assertions there cannot capture the interleavings themselves, so these
// tests execute the REAL page code (transpiled from src/pages/*.tsx with the
// dashboard's own babel toolchain) against a minimal hooks driver and
// fetch stubs whose responses resolve in a controlled order. Each test
// reproduces the exact stale-write interleaving from the review: the older
// request's response lands LAST and must not overwrite the newer data.
//
// The hooks driver mirrors React's hook semantics closely enough for these
// pages: one cursor shared by useState/useRef, setters that support both
// value and functional updates, and re-renders by re-invoking the component
// function (effects are recorded, never auto-run — each test decides when
// an effect fires and runs the previous effect's cleanup itself, exactly
// like React does before re-running a changed effect).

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
  const slots = [];          // useState/useRef storage, indexed by hook order
  const driver = {
    slots,
    // useMemo/useCallback caches keyed by call order; they have always been
    // kept out of the shared cursor, and the existing page slot maps depend
    // on that. Tracking their deps lets tests emulate React's re-run rules.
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
      // Record the dependency array so a test can emulate React's decision to
      // re-run an effect only when one of its dependencies changed.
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

function loadPageModule(relativePath, moduleStubs, driver) {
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
    if (name === '../utils/text') return loadPageModule('src/utils/text.ts', moduleStubs, driver);
    if (name === '../utils/clipboard') return loadPageModule('src/utils/clipboard.ts', moduleStubs, driver);
    throw new Error(`unexpected require from ${relativePath}: ${name}`);
  };
  const fn = new Function('require', 'module', 'exports', code);
  fn(requireStub, module, module.exports);
  return module.exports;
}

// Records every call to `names` as a deferred the test resolves by hand.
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

async function renderReuseReview(label = '', state = '') {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs([
    'fetchReuseSessions', 'decideReuseLabel', 'runReuseJudgements',
  ]);
  const page = loadPageModule('src/pages/ReuseLabelsPage.tsx', {
    '../i18n': { useI18n: () => ({ t: (key) => key }) },
    '../utils/apiClient': stubs,
    '../utils/setSelection': loadPageModule('src/utils/setSelection.ts', {}, driver),
    '../types/reuse': { ASSIGNABLE_LABELS: ['good', 'bad', 'useless'] },
  }, driver).ReuseLabelsPage;
  driver.render(page);
  assert.deepEqual(driver.slots[0].value, []);
  driver.slots[1].setter(label);
  driver.slots[2].setter(state);
  const initialEffects = driver.render(page).effects;
  const unmount = initialEffects[0]();
  initialEffects[1]();
  const row = (id) => ({ session_id: id, effective_label: label || 'unknown',
    confirm_state: state || 'unconfirmed', human_backed: false, auto_rules: [] });
  const original = row('target');
  calls.fetchReuseSessions[0].resolve({ sessions: [original, row('other')] });
  await settle();
  function button(text, id = 'target') {
    const tree = driver.render(page).element;
    const item = findElement(tree, (node) => node.type === 'li' && node.props.key === id);
    const result = findElement(item, (node) => node.type === 'button' && elementText(node).join('') === text);
    assert.ok(result, `visible action ${text}`);
    return result;
  }
  return { driver, page, calls, original, button, unmount };
}

for (const scenario of [
  { name: 'confirm-state filter', label: '', state: 'unconfirmed', action: 'reuse.confirm',
    update: { confirm_state: 'confirmed', human_backed: true } },
  { name: 'label filter', label: 'unknown', state: '', action: 'good',
    update: { effective_label: 'good', confirm_state: 'overridden', human_backed: true } },
]) {
  test(`reuse decisions remove rows outside the ${scenario.name} and prune their selection`, async () => {
    const { driver, calls, original, button } = await renderReuseReview(scenario.label, scenario.state);
    driver.slots[3].setter(new Set(['target', 'other']));
    const pending = button(scenario.action).props.onClick();
    calls.decideReuseLabel[0].resolve({ ...original, ...scenario.update });
    await pending;
    assert.deepEqual(driver.slots[0].value.map((row) => row.session_id), ['other']);
    assert.deepEqual([...driver.slots[3].value], ['other']);
  });
}

test('reuse rejudging applies the current label filter to the refreshed row', async () => {
  const { driver, calls, original, button } = await renderReuseReview('unknown');
  driver.slots[3].setter(new Set(['target']));
  const pending = button('reuse.rejudge').props.onClick();
  calls.runReuseJudgements[0].resolve({ examined: 1, judged: 1 });
  await settle();
  calls.fetchReuseSessions[1].resolve({ sessions: [{ ...original, effective_label: 'good' }] });
  await pending;
  assert.deepEqual(driver.slots[0].value.map((row) => row.session_id), ['other']);
  assert.equal(driver.slots[3].value.size, 0);
});

test('a reuse decision still matching the filters preserves order and selection', async () => {
  const { driver, calls, original, button } = await renderReuseReview('unknown');
  driver.slots[3].setter(new Set(['target']));
  const pending = button('reuse.confirm').props.onClick();
  const updated = { ...original, confirm_state: 'confirmed', human_backed: true };
  calls.decideReuseLabel[0].resolve(updated);
  await pending;
  assert.deepEqual(driver.slots[0].value.map((row) => row.session_id), ['target', 'other']);
  assert.equal(driver.slots[0].value[0], updated);
  assert.deepEqual([...driver.slots[3].value], ['target']);
});

test('reuse confirm supersedes a pending pre-commit list read under the active filter', async () => {
  const { driver, page, calls, original, button } = await renderReuseReview('unknown');
  const decidePromise = button('reuse.confirm').props.onClick();

  driver.slots[1].setter('');
  const staleLoadPromise = driver.render(page).effects[1]();
  const staleRead = calls.fetchReuseSessions[1];
  assert.equal(driver.slots[4].value, true);

  const confirmed = { ...original, confirm_state: 'confirmed', human_backed: true };
  calls.decideReuseLabel[0].resolve(confirmed);
  await settle();

  assert.equal(calls.fetchReuseSessions.length, 3, 'pending pre-commit read must trigger fresh load');
  assert.deepEqual(calls.fetchReuseSessions[2].args[0], {
    label: undefined,
    confirmState: undefined,
    limit: 200,
  });

  const postCommitOther = {
    session_id: 'other',
    effective_label: 'good',
    confirm_state: 'unconfirmed',
    human_backed: false,
    auto_rules: [],
  };
  calls.fetchReuseSessions[2].resolve({ sessions: [confirmed, postCommitOther] });
  await decidePromise;

  // Older pre-commit read resolves LAST and must be dropped.
  staleRead.resolve({ sessions: [original] });
  await staleLoadPromise;

  assert.equal(driver.slots[0].value[0].confirm_state, 'confirmed');
  assert.equal(driver.slots[0].value.length, 2);
  assert.equal(driver.slots[4].value, false);
  assert.equal(driver.slots[7].value, null);
});

test('reuse confirm suppresses an error from a superseded pre-commit list read', async () => {
  const { driver, page, calls, original, button } = await renderReuseReview('unknown');
  const decidePromise = button('reuse.confirm').props.onClick();

  driver.slots[1].setter('good');
  const staleLoadPromise = driver.render(page).effects[1]();
  const staleRead = calls.fetchReuseSessions[1];

  const confirmed = { ...original, confirm_state: 'confirmed', human_backed: true };
  calls.decideReuseLabel[0].resolve(confirmed);
  await settle();

  assert.equal(calls.fetchReuseSessions.length, 3);
  calls.fetchReuseSessions[2].resolve({ sessions: [confirmed] });
  await decidePromise;

  // Older pre-commit read rejects LAST; error must stay cleared.
  staleRead.reject(new Error('stale list failed'));
  await staleLoadPromise;

  assert.deepEqual(driver.slots[0].value, [confirmed]);
  assert.equal(driver.slots[4].value, false);
  assert.equal(driver.slots[7].value, null);
});

test('reuse rejudge retires an in-flight pre-rejudge list read and honours current filters', async () => {
  const { driver, page, calls, original, button } = await renderReuseReview('unknown');
  const rejudgePromise = button('reuse.rejudge').props.onClick();

  driver.slots[1].setter('good');
  const staleLoadPromise = driver.render(page).effects[1]();
  const staleRead = calls.fetchReuseSessions[1];

  calls.runReuseJudgements[0].resolve({ examined: 1, judged: 1 });
  await settle();

  assert.equal(calls.fetchReuseSessions.length, 3);
  assert.deepEqual(calls.fetchReuseSessions[2].args[0], {
    label: 'good',
    confirmState: undefined,
    limit: 200,
  });

  const rejudged = { ...original, effective_label: 'good', llm_label: 'good' };
  calls.fetchReuseSessions[2].resolve({ sessions: [rejudged] });
  await rejudgePromise;

  // Older pre-rejudge read settles LAST and must not restore the old label.
  staleRead.resolve({ sessions: [original] });
  await staleLoadPromise;

  assert.deepEqual(driver.slots[0].value, [rejudged]);
  assert.equal(driver.slots[4].value, false);
  assert.equal(driver.slots[7].value, null);
});

test('reuse rejudge suppresses an error from a superseded pre-rejudge list read', async () => {
  const { driver, page, calls, original, button } = await renderReuseReview('unknown');
  const rejudgePromise = button('reuse.rejudge').props.onClick();

  driver.slots[1].setter('');
  const staleLoadPromise = driver.render(page).effects[1]();
  const staleRead = calls.fetchReuseSessions[1];

  calls.runReuseJudgements[0].resolve({ examined: 1, judged: 1 });
  await settle();

  assert.equal(calls.fetchReuseSessions.length, 3);
  const rejudged = { ...original, effective_label: 'good', llm_label: 'good' };
  calls.fetchReuseSessions[2].resolve({ sessions: [rejudged] });
  await rejudgePromise;

  staleRead.reject(new Error('stale rejudge list failed'));
  await staleLoadPromise;

  assert.deepEqual(driver.slots[0].value, [rejudged]);
  assert.equal(driver.slots[4].value, false);
  assert.equal(driver.slots[7].value, null);
});

test('failed reuse decision leaves an in-flight list read intact without issuing another load', async () => {
  const { driver, page, calls, button } = await renderReuseReview('unknown');
  const decidePromise = button('reuse.confirm').props.onClick();

  driver.slots[1].setter('');
  const activeLoadPromise = driver.render(page).effects[1]();
  const activeRead = calls.fetchReuseSessions[1];

  calls.decideReuseLabel[0].reject(new Error('decision failed'));
  await decidePromise;
  assert.equal(calls.fetchReuseSessions.length, 2, 'failed mutation must not start a replacement load');
  assert.equal(driver.slots[7].value, 'decision failed');

  const fresh = {
    session_id: 'fresh',
    effective_label: 'good',
    confirm_state: 'unconfirmed',
    human_backed: false,
    auto_rules: [],
  };
  activeRead.resolve({ sessions: [fresh] });
  await activeLoadPromise;

  assert.deepEqual(driver.slots[0].value, [fresh]);
  assert.equal(driver.slots[4].value, false);
  assert.equal(driver.slots[7].value, 'decision failed');
});

test('reuse page survives React 18 StrictMode mount-unmount-remount without load deadlock', async () => {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs([
    'fetchReuseSessions', 'decideReuseLabel', 'runReuseJudgements',
  ]);
  const page = loadPageModule('src/pages/ReuseLabelsPage.tsx', {
    '../i18n': { useI18n: () => ({ t: (key) => key }) },
    '../utils/apiClient': stubs,
    '../utils/setSelection': loadPageModule('src/utils/setSelection.ts', {}, driver),
    '../types/reuse': { ASSIGNABLE_LABELS: ['good', 'bad', 'useless'] },
  }, driver).ReuseLabelsPage;

  // Mount 1: run both effects in declaration order.
  const mount1 = driver.render(page).effects;
  const cleanup1 = mount1[0]();
  const load1 = mount1[1]();
  assert.equal(calls.fetchReuseSessions.length, 1);
  assert.equal(driver.slots[4].value, true);

  // StrictMode simulated unmount: run cleanup.
  cleanup1();
  assert.equal(calls.fetchReuseSessions[0].args[1]?.signal?.aborted, true);

  // StrictMode simulated remount: run both effects in declaration order.
  const mount2 = driver.render(page).effects;
  const cleanup2 = mount2[0]();
  const load2 = mount2[1]();
  assert.equal(calls.fetchReuseSessions.length, 2, 'remount must issue a fresh load');

  // Aborted mount-1 fetch rejects; mount-2 fetch resolves.
  calls.fetchReuseSessions[0].reject(new DOMException('Aborted', 'AbortError'));
  await load1;
  const remountRow = {
    session_id: 'remounted',
    effective_label: 'unknown',
    confirm_state: 'unconfirmed',
    human_backed: false,
    auto_rules: [],
  };
  calls.fetchReuseSessions[1].resolve({ sessions: [remountRow] });
  await load2;
  await settle();

  assert.deepEqual(driver.slots[0].value, [remountRow]);
  assert.equal(driver.slots[4].value, false, 'loading must clear after StrictMode remount');
  assert.equal(driver.slots[7].value, null);
  cleanup2();
});

test('reuse judge stops after the submitted row and allows another run', async () => {
  const { driver, page, calls, original, unmount } = await renderReuseReview('unknown');
  driver.slots[3].setter(new Set(['target', 'other', 'third']));
  const action = (key) => findElement(driver.render(page).element,
    (node) => node.type === 'button' && elementText(node).join('').includes(key));
  const result = { judged: 1, skipped: 0, failed: 0, downgraded: 0,
    judged_good: 1, judged_bad: 0, judged_unclear: 0 };
  const pending = action('reuse.runJudgeSelected').props.onClick();
  calls.runReuseJudgements[0].resolve(result);
  await settle();
  assert.equal(calls.runReuseJudgements.length, 2);
  const buttons = (key) => collectElements(driver.render(page).element)
    .filter(node => node.type === 'button' && elementText(node).join('').includes(key));
  const stops = buttons('reuse.stopJudge');
  assert.equal(stops.length, 2, 'toolbar and selection bar both offer Stop');
  assert.match(stops[0].props.className, /\bpx-3 py-1\.5 text-sm\b/);
  assert.match(stops[1].props.className, /\bpx-2 py-1 text-xs\b/);
  stops[1].props.onClick();
  assert.deepEqual(buttons('reuse.stoppingJudge').map(node => node.props.disabled), [true, true]);
  assert.equal(calls.runReuseJudgements[1].args[1].signal.aborted, false);
  calls.runReuseJudgements[1].resolve(result);
  await settle();
  assert.equal(calls.runReuseJudgements.length, 2);
  calls.fetchReuseSessions[1].resolve({ sessions: [original] });
  await pending;
  assert.equal(driver.slots[9].value.examined, 2);
  assert.equal(driver.slots[9].value.judged, 2);
  driver.slots[3].setter(new Set(['target']));
  const next = action('reuse.runJudgeSelected').props.onClick();
  assert.equal(calls.runReuseJudgements.length, 3);
  unmount();
  calls.runReuseJudgements[2].resolve(result);
  await next;
});

test('reuse batch judge aborts in-flight loop on unmount and stops firing paid requests', async () => {
  const { driver, page, calls, unmount } = await renderReuseReview('unknown', 'unconfirmed');
  driver.slots[3].setter(new Set(['target', 'other', 'third']));
  const tree = driver.render(page).element;
  const judgeBtn = findElement(
    tree,
    (node) => node.type === 'button' && elementText(node).join('').includes('reuse.runJudgeSelected'),
  );
  assert.ok(judgeBtn, 'judge button must be visible');

  const judgePromise = judgeBtn.props.onClick();
  assert.equal(calls.runReuseJudgements.length, 1);
  const firstSignal = calls.runReuseJudgements[0].args[1]?.signal;
  assert.ok(firstSignal instanceof AbortSignal, 'onJudge must pass AbortSignal');
  assert.equal(firstSignal.aborted, false);

  // Unmount mid-loop while the first paid LLM call is still in-flight.
  unmount();
  assert.equal(firstSignal.aborted, true, 'unmount must abort the active judge request');

  calls.runReuseJudgements[0].reject(new DOMException('Aborted', 'AbortError'));
  await judgePromise;
  await settle();

  assert.equal(calls.runReuseJudgements.length, 1, 'unmounted loop must not fire extra paid judge calls');
  assert.equal(calls.fetchReuseSessions.length, 1, 'unmounted loop must not trigger post-judge load');
  assert.equal(driver.slots[9].value, null, 'judge report must not be written after unmount');
  assert.equal(driver.slots[11].value, null, 'panel must not be switched after unmount');
  assert.equal(driver.slots[7].value, null, 'abort must not surface an error banner');
});

test('reuse runAction blocks rapid double-click duplicate mutations synchronously', async () => {
  const { calls, original, button } = await renderReuseReview('unknown');
  const confirmBtn = button('reuse.confirm');

  // Fire two clicks synchronously before React re-renders disabled={busy !== null}.
  const first = confirmBtn.props.onClick();
  const second = confirmBtn.props.onClick();
  assert.equal(calls.decideReuseLabel.length, 1, 'second synchronous click must be ignored');

  calls.decideReuseLabel[0].resolve({ ...original, confirm_state: 'confirmed', human_backed: true });
  await Promise.all([first, second]);

  // Once settled, a subsequent click is allowed again.
  const third = button('reuse.confirm', 'other').props.onClick();
  assert.equal(calls.decideReuseLabel.length, 2, 'action must unlock after previous settles');
  calls.decideReuseLabel[1].resolve({ ...original, session_id: 'other', confirm_state: 'confirmed', human_backed: true });
  await third;
});

test('reuse onRejudge preserves active label and state filters and prunes filtered-out rows', async () => {
  const { driver, calls, button } = await renderReuseReview('unknown', 'unconfirmed');
  driver.slots[3].setter(new Set(['target', 'other']));

  const pending = button('reuse.rejudge').props.onClick();
  assert.equal(calls.runReuseJudgements.length, 1);
  assert.ok(calls.runReuseJudgements[0].args[1]?.signal instanceof AbortSignal);

  calls.runReuseJudgements[0].resolve({ examined: 1, judged: 1 });
  await settle();

  assert.equal(calls.fetchReuseSessions.length, 2);
  assert.deepEqual(calls.fetchReuseSessions[1].args[0], {
    label: 'unknown',
    confirmState: 'unconfirmed',
    limit: 200,
  });
  assert.ok(calls.fetchReuseSessions[1].args[1]?.signal instanceof AbortSignal);

  // Backend filtered out 'target' because rejudging changed its effective_label.
  const remainingOther = driver.slots[0].value.find((row) => row.session_id === 'other');
  calls.fetchReuseSessions[1].resolve({ sessions: [remainingOther] });
  await pending;

  assert.deepEqual(driver.slots[0].value.map((row) => row.session_id), ['other']);
  assert.deepEqual([...driver.slots[3].value], ['other']);
});

test('reuse onRejudge drops stale refresh if filter changed and new load already finished', async () => {
  const { driver, page, calls, original, button } = await renderReuseReview('unknown', 'unconfirmed');
  const pending = button('reuse.rejudge').props.onClick();
  calls.runReuseJudgements[0].resolve({ examined: 1, judged: 1 });
  await settle();

  // onRejudge issued its filtered refresh under label='unknown'.
  assert.equal(calls.fetchReuseSessions.length, 2);
  const staleRejudgeRefresh = calls.fetchReuseSessions[1];

  // Meanwhile the user switches to label='good' and that new load completes
  // with the rejudged target row already present in the new list.
  driver.slots[1].setter('good');
  const filterLoadPromise = driver.render(page).effects[1]();
  assert.equal(calls.fetchReuseSessions.length, 3);
  const rejudgedGood = { ...original, effective_label: 'good', llm_label: 'good' };
  calls.fetchReuseSessions[2].resolve({ sessions: [rejudgedGood] });
  await filterLoadPromise;
  await settle();

  // The older onRejudge refresh (for label='unknown') resolves LAST without
  // 'target' — it must NOT delete 'target' from the newer 'good' list.
  staleRejudgeRefresh.resolve({ sessions: [] });
  await pending;

  assert.deepEqual(driver.slots[0].value, [rejudgedGood]);
});

// Mirrors the shared helper's contract: the evidence link may only name a case
// belonging to a visible (agent-filtered) violation row. The real derivation is
// covered against the compiled module in apiClient-regression.
const firstCorrelatedCaseIdStub = (violations, agentIdFilter) => (
  (agentIdFilter ? violations.filter((v) => v.agent_id === agentIdFilter) : violations)
    .find((v) => v.case_id)?.case_id
);

// RichText only sanitizes its text for display, and the sanitizer has its own
// suite; here it yields the text so the page tree keeps the same content.
const richTextStub = { RichText: ({ children }) => children };

// Depth-first walk over the classic-runtime element tree produced by the
// react stub in loadPageModule.
function findElement(node, predicate) {
  if (node == null || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElement(child, predicate);
      if (found) return found;
    }
    return null;
  }
  if (predicate(node)) return node;
  return findElement(node.children, predicate);
}

function elementText(node) {
  if (node == null || typeof node === 'boolean') return [];
  if (typeof node === 'string' || typeof node === 'number') return [String(node)];
  if (Array.isArray(node)) return node.flatMap(elementText);
  return elementText(node.children);
}

// ─── SecurityObservabilityPage ────────────────────────────────────────────────
//
// Hook-slot map (useState and useRef share one cursor, exactly like React;
// verified by the sanity checks below — if a page edit reorders the hooks,
// the sanity assertion names the slot that moved):
//   2 activeTab ('overview') · 3 status · 20 eventDetail · 23 securitySessions
//   26 selectedSessionId · 38/39/40/41 overview/events/sessions/eventDetail refs
// useCallback order: loadStatus, loadOverview, loadEvents, loadSessions,
//   loadEventDetail, queryEvents, clearEventFilters, handleRefresh.

function renderSecurityPage() {
  const { calls, stubs } = deferredFetchStubs([
    'fetchSecurityCountBy',
    'fetchSecurityEvent',
    'fetchSecurityEvents',
    'fetchSecurityRuns',
    'fetchSecuritySessions',
    'fetchSecurityStatus',
    'fetchSecuritySummary',
    'fetchSecurityTimeline',
  ]);
  const driver = createHooksDriver();
  const moduleStubs = {
    '../i18n': { useI18n: () => ({ t: (key) => key }) },
    '../components/DateTimePicker': componentStub('DateTimePicker'),
    '../utils/apiClient': { ...stubs },
    './security/EventDetailDrawer': componentStub('EventDetailDrawer'),
    './security/EventsTab': componentStub('EventsTab'),
    './security/OverviewTab': componentStub('OverviewTab'),
    './security/TimelineTab': componentStub('TimelineTab'),
    './security/common': { ...componentStub('StatePill'), ...componentStub('StatusPanel') },
    './security/types': {
      EMPTY_EVENT_FILTERS: {},
      EVENT_PAGE_SIZE: 50,
      OVERVIEW_EVENT_SAMPLE_LIMIT: 5,
    },
    './security/utils': {
      buildObservabilityContextById: () => ({}),
      errorMessage: (error) => String((error && error.message) || error),
      mapToCountItems: () => [],
      msToNs: (ms) => ms * 1_000_000,
    },
  };
  const pageModule = loadPageModule('src/pages/SecurityObservabilityPage.tsx', moduleStubs, driver);
  const page = pageModule.SecurityObservabilityPage;
  assert.equal(typeof page, 'function', 'SecurityObservabilityPage must be a component');
  driver.render(page);
  // Sanity: the hook-slot map above must match the page's real hook order.
  assert.equal(driver.slots[2].value, 'overview', 'slot 2 must be activeTab');
  assert.equal(driver.slots[38] && typeof driver.slots[38].value.current, 'number',
    'slot 38 must be a request-id ref');
  // The page starts unavailable (status null); make the daemon reachable so
  // loadSessions' availability guard lets it run, then re-render so the
  // loaders close over the available state.
  driver.slots[3].setter({ state: 'daemon_reachable', data: {} });
  const rendered = driver.render(page);
  return { calls, driver, rendered, page };
}

const DIMENSIONS = ['summary', 'perf', 'perfIssues', 'cost', 'costWaste', 'accuracy'];
const WIRE_DIMENSIONS = ['summary', 'perf', 'perf-issues', 'cost', 'cost-waste', 'accuracy'];

function dimensionPayload(dim, marker) {
  return dim === 'accuracy'
    ? { extraction: { final_answer: marker }, failures: [], issues: [] }
    : { marker };
}

function storedReport(marker) {
  return Object.fromEntries([
    ['summary', dimensionPayload('summary', marker)],
    ['perf', dimensionPayload('perf', marker)],
    ['perf_issues', dimensionPayload('perfIssues', marker)],
    ['cost', dimensionPayload('cost', marker)],
    ['cost_waste', dimensionPayload('costWaste', marker)],
    ['accuracy', dimensionPayload('accuracy', marker)],
  ]);
}

function renderOptimizationPage() {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs(['fetchOptimizeResults', 'runOptimizeDimension']);
  class ApiRequestError extends Error {
    constructor() {
      super('LLM not configured');
      this.status = 400;
      this.body = { error: 'llm_not_configured' };
    }
  }
  const module = loadPageModule(
    'src/pages/OptimizationPage.tsx',
    {
      'react-router-dom': {
        useParams: () => ({ sessionId: 'session-a' }),
        useNavigate: () => () => {},
      },
      recharts: {},
      '../utils/apiClient': { ...stubs, ApiRequestError },
      '../utils/formatDuration': {},
      '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en' },
      '../utils/accuracyAttribution': {},
      '../components/TokenFlameChart': {},
      '../utils/richText': richTextStub,
    },
    driver,
  );
  // Obtain the actual private session component from the exported route's
  // element, without injecting exports or replacing production functions.
  const page = driver.render(module.OptimizationPage).element.type;
  let cleanup;
  async function visit(sessionId, history = storedReport('current')) {
    if (cleanup) cleanup();
    const rendered = driver.render(page, { sessionId });
    cleanup = rendered.effects[0]();
    calls.fetchOptimizeResults.at(-1).resolve(history);
    await settle();
    return driver.render(page, { sessionId });
  }
  return { driver, calls, page, visit, unmount: () => cleanup(), ApiRequestError };
}

for (const fails of [false, true]) {
  test(`optimization: A-B-A drops every old dimension ${fails ? 'failure' : 'result'}`, async () => {
    const probe = renderOptimizationPage();
    const initial = await probe.visit('session-a');
    initial.callbacks[1](DIMENSIONS);
    assert.deepEqual(
      probe.calls.runOptimizeDimension.map((call) => call.args),
      WIRE_DIMENSIONS.map((dim) => ['session-a', dim]),
    );
    await probe.visit('session-b');
    await probe.visit('session-a');
    const report = probe.driver.slots[0].value;
    const progress = probe.driver.slots[1].value;
    for (const [index, call] of probe.calls.runOptimizeDimension.entries()) {
      if (fails) call.reject(new probe.ApiRequestError());
      else call.resolve(dimensionPayload(DIMENSIONS[index], 'old'));
    }
    await settle();
    assert.deepEqual(probe.driver.slots[0].value, report, 'the current report must survive');
    assert.deepEqual(
      probe.driver.slots[1].value,
      progress,
      'current completion flags must survive',
    );
    assert.equal(probe.driver.slots[3].value, false, 'old configuration errors must be ignored');
    assert.equal(probe.driver.slots[4].value, null, 'old accuracy errors must be ignored');
  });
}

test('optimization: ordinary A-B navigation still drops old results', async () => {
  const probe = renderOptimizationPage();
  const initial = await probe.visit('session-a');
  initial.callbacks[1](DIMENSIONS);
  await probe.visit('session-b');
  const report = probe.driver.slots[0].value;
  probe.calls.runOptimizeDimension.forEach((call, index) =>
    call.resolve(dimensionPayload(DIMENSIONS[index], 'old')),
  );
  await settle();
  assert.deepEqual(probe.driver.slots[0].value, report);
});

for (const fails of [false, true]) {
  test(`optimization: a new analysis supersedes the previous ${fails ? 'failure' : 'result'}`, async () => {
    const probe = renderOptimizationPage();
    let rendered = await probe.visit('session-a');
    rendered.callbacks[2]();
    rendered = probe.driver.render(probe.page, { sessionId: 'session-a' });
    rendered.callbacks[2]();
    const calls = probe.calls.runOptimizeDimension;
    assert.equal(calls.length, 12);
    calls
      .slice(6)
      .forEach((call, index) => call.resolve(dimensionPayload(DIMENSIONS[index], 'new-run')));
    await settle();
    const report = probe.driver.slots[0].value;
    calls.slice(0, 6).forEach((call, index) => {
      if (fails) call.reject(new probe.ApiRequestError());
      else call.resolve(dimensionPayload(DIMENSIONS[index], 'old-run'));
    });
    await settle();
    assert.deepEqual(probe.driver.slots[0].value, report);
    assert.ok(Object.values(probe.driver.slots[1].value).every((value) => value === 'done'));
    assert.equal(probe.driver.slots[3].value, false);
    assert.equal(probe.driver.slots[4].value, null);
  });
}

test('optimization: automatic analysis only fills missing dimensions', async () => {
  const probe = renderOptimizationPage();
  const history = storedReport('stored');
  delete history.summary;
  delete history.cost_waste;
  const rendered = await probe.visit('session-a', history);
  rendered.effects[1]();
  assert.deepEqual(
    probe.calls.runOptimizeDimension.map((call) => call.args[1]),
    ['summary', 'cost-waste'],
  );
  const perf = probe.driver.slots[0].value.perf;
  probe.calls.runOptimizeDimension[0].resolve(dimensionPayload('summary', 'fresh'));
  probe.calls.runOptimizeDimension[1].resolve(dimensionPayload('costWaste', 'fresh'));
  await settle();
  assert.deepEqual(probe.driver.slots[0].value.perf, perf);
  assert.equal(probe.driver.slots[0].value.summary.marker, 'fresh');
  assert.equal(probe.driver.slots[0].value.cost_waste.marker, 'fresh');
  assert.ok(Object.values(probe.driver.slots[1].value).every((value) => value === 'done'));
});

test('optimization: unmount invalidates dimensions and current failures remain visible', async () => {
  const probe = renderOptimizationPage();
  const rendered = await probe.visit('session-a');
  rendered.callbacks[1](['summary', 'accuracy']);
  probe.calls.runOptimizeDimension[0].reject(new probe.ApiRequestError());
  await settle();
  assert.equal(probe.driver.slots[1].value.summary, 'error');
  assert.equal(probe.driver.slots[3].value, true);
  const report = probe.driver.slots[0].value;
  const progress = probe.driver.slots[1].value;
  probe.unmount();
  probe.calls.runOptimizeDimension[1].resolve(dimensionPayload('accuracy', 'unmounted'));
  await settle();
  assert.deepEqual(probe.driver.slots[0].value, report);
  assert.deepEqual(probe.driver.slots[1].value, progress);
});

for (const fails of [false, true]) {
  test(`security status: locale reload drops the older ${fails ? 'failure' : 'response'}`, async () => {
    const { calls, driver, rendered, page } = renderSecurityPage();
    const cleanup = rendered.effects[0]();
    const next = driver.render(page); // i18n stub supplies the new locale's t
    if (cleanup) cleanup();
    next.effects[0]();
    assert.equal(calls.fetchSecurityStatus.length, 2);
    calls.fetchSecurityStatus[1].resolve({ state: 'daemon_reachable', data: { marker: 'new' } });
    await settle();
    if (fails) calls.fetchSecurityStatus[0].reject(new Error('old failure'));
    else calls.fetchSecurityStatus[0].resolve({ state: 'daemon_unreachable', data: {} });
    await settle();
    assert.equal(driver.slots[3].value?.data?.marker, 'new');
    assert.equal(driver.slots[4].value, false);
    assert.equal(driver.slots[5].value, null);
  });
}

test('security status: old finally does not clear the newer loading flag', async () => {
  const { calls, driver, rendered } = renderSecurityPage();
  const first = rendered.callbacks[0]();
  const second = rendered.callbacks[0]();
  calls.fetchSecurityStatus[0].reject(new Error('old failure'));
  await first;
  assert.equal(driver.slots[4].value, true);
  assert.equal(driver.slots[5].value, null);
  calls.fetchSecurityStatus[1].reject(new Error('current failure'));
  await second;
  assert.equal(driver.slots[3].value, null);
  assert.equal(driver.slots[4].value, false);
  assert.equal(driver.slots[5].value, 'current failure');
});

test('security status: unmount invalidates pending success and failure', async () => {
  for (const fails of [false, true]) {
    const { calls, driver, rendered } = renderSecurityPage();
    const cleanup = rendered.effects[0]();
    const status = driver.slots[3].value;
    if (cleanup) cleanup();
    if (fails) calls.fetchSecurityStatus[0].reject(new Error('after unmount'));
    else calls.fetchSecurityStatus[0].resolve({ state: 'daemon_unreachable', data: {} });
    await settle();
    assert.deepEqual(driver.slots[3].value, status);
    assert.equal(driver.slots[5].value, null);
  }
});

test('security sessions: an older loadSessions response must not survive a newer overview batch', async () => {
  const { calls, driver, rendered } = renderSecurityPage();
  const loadOverview = rendered.callbacks[1];
  const loadSessions = rendered.callbacks[3];

  // 1. Enter the timeline tab: loadSessions starts with the old range.
  const sessionsPromise = loadSessions();
  assert.equal(calls.fetchSecuritySessions.length, 1, 'loadSessions must fetch sessions');

  // 2. The time range changes: a newer overview batch (which also fetches
  //    sessions for the cards) supersedes the in-flight loadSessions.
  const overviewPromise = loadOverview();
  assert.equal(calls.fetchSecuritySummary.length, 1);
  assert.equal(calls.fetchSecuritySessions.length, 2, 'overview batch must fetch sessions too');

  // 3. The overview batch resolves first with the NEW range's sessions.
  calls.fetchSecuritySummary[0].resolve({ data: {} });
  for (let i = 0; i < 4; i += 1) calls.fetchSecurityCountBy[i].resolve({ data: { items: [] } });
  calls.fetchSecurityEvents[0].resolve({ data: { items: [] } });
  calls.fetchSecuritySessions[1].resolve({
    state: 'ok',
    data: { items: [{ session_id: 'new-range-session' }] },
  });
  await overviewPromise;
  await settle();

  // 4. The OLD loadSessions response lands last with the old range.
  calls.fetchSecuritySessions[0].resolve({
    state: 'ok',
    data: { items: [{ session_id: 'old-range-session' }] },
  });
  await sessionsPromise;
  await settle();
  await settle();

  const sessions = driver.slots[23].value;
  assert.ok(sessions, 'securitySessions must be set');
  assert.deepEqual(
    sessions.data.items.map((s) => s.session_id),
    ['new-range-session'],
    'the older loadSessions response must not overwrite the newer overview batch',
  );
  assert.equal(
    driver.slots[26].value,
    'new-range-session',
    'selectedSessionId must follow the surviving (newest) sessions response',
  );
});

test('security sessions: a superseded loadSessions still clears its loading flag', async () => {
  const { calls, driver, rendered } = renderSecurityPage();
  const loadOverview = rendered.callbacks[1];
  const loadSessions = rendered.callbacks[3];

  // 1. Entering the timeline runs loadSessions, which owns the sessions
  //    spinner (slot 24) that disables the session <select>.
  const sessionsPromise = loadSessions();
  assert.equal(calls.fetchSecuritySessions.length, 1);
  assert.equal(driver.slots[24].value, true, 'slot 24 must be sessionsLoading');

  // 2. A newer overview batch (which also fetches sessions for the cards)
  //    supersedes the in-flight loadSessions; it never touches the spinner.
  const overviewPromise = loadOverview();
  assert.equal(calls.fetchSecuritySessions.length, 2);
  calls.fetchSecuritySummary[0].resolve({ state: 'ok', data: {} });
  for (let i = 0; i < 4; i += 1) calls.fetchSecurityCountBy[i].resolve({ state: 'ok', data: { items: [] } });
  calls.fetchSecurityEvents[0].resolve({ state: 'ok', data: { items: [] } });
  calls.fetchSecuritySessions[1].resolve({
    state: 'ok',
    data: { items: [{ session_id: 'new-range-session' }] },
  });
  await overviewPromise;
  await settle();
  assert.equal(driver.slots[24].value, true,
    'the overview batch must not clear the sessions spinner');

  // 3. The superseded response lands last. Its state writes are dropped, but
  //    it must still clear the spinner or the <select> stays disabled forever.
  calls.fetchSecuritySessions[0].resolve({
    state: 'ok',
    data: { items: [{ session_id: 'old-range-session' }] },
  });
  await sessionsPromise;
  await settle();
  assert.equal(driver.slots[24].value, false,
    'a superseded loadSessions must still clear sessionsLoading');
});

test('security event detail: clicking A then B with A resolving last must still show B', async () => {
  const { calls, driver, rendered } = renderSecurityPage();
  const loadEventDetail = rendered.callbacks[4];

  const first = loadEventDetail('event-a');
  const second = loadEventDetail('event-b');
  assert.equal(calls.fetchSecurityEvent.length, 2);

  // B resolves first and becomes the drawer content; A is slower and lands last.
  calls.fetchSecurityEvent[1].resolve({ state: 'ok', data: { event_id: 'event-b' } });
  calls.fetchSecurityEvent[0].resolve({ state: 'ok', data: { event_id: 'event-a' } });
  await first;
  await second;
  await settle();

  assert.equal(driver.slots[20].value?.data?.event_id, 'event-b',
    'the drawer body must match the newest click, not the slowest response');
  assert.equal(driver.slots[21].value, false,
    'the detail loading flag must be cleared by the newest request only');
});

test('security events query: the Query button re-issues the request with unchanged filters', async () => {
  const { calls, driver, page } = renderSecurityPage();

  // Enter the events tab: the dep-driven effect issues the first page request.
  driver.slots[2].setter('events');
  const rendered = driver.render(page);
  rendered.effects[2]();
  assert.equal(calls.fetchSecurityEvents.length, 1, 'entering the tab must load the first page');
  calls.fetchSecurityEvents[0].resolve({
    state: 'ok',
    data: { items: [], total: 0, offset: 0, limit: 25, next_offset: null },
  });
  await settle();

  // Render the REAL EventsTab with the props the page passed, then invoke the
  // Query button's actual onClick. The draft filters are still the same object
  // as the applied ones, which is exactly the case that used to make React
  // bail out of the state write and skip the reload.
  const tabElement = findElement(rendered.element, (node) => (
    node.props && typeof node.props.loadEvents === 'function' && node.props.eventFilters
  ));
  assert.ok(tabElement, 'the events tab must be rendered');
  const eventsTabDriver = createHooksDriver();
  const eventsTabModule = loadPageModule('src/pages/security/EventsTab.tsx', {
    '../../i18n': { useI18n: () => ({ t: (key) => key }) },
    './EventTable': componentStub('EventTable'),
    './types': { EMPTY_EVENT_FILTERS: {} },
  }, eventsTabDriver);
  const tabRendered = eventsTabDriver.render(eventsTabModule.EventsTab, tabElement.props);
  const queryButton = findElement(tabRendered.element, (node) => (
    node.type === 'button' && elementText(node).includes('common.query')
  ));
  assert.ok(queryButton, 'the Query button must exist');
  await queryButton.props.onClick();

  assert.equal(
    calls.fetchSecurityEvents.length,
    2,
    'Query must re-issue the request even when the draft filters are unchanged',
  );
});

test('security observability: clearing selectedSessionId clears stale runs, runId, timeline, and errors', async () => {
  const { calls, driver, page } = renderSecurityPage();

  driver.slots[2].setter('timeline');
  driver.slots[26].setter('session-a');
  let rendered = driver.render(page);
  rendered.effects[5]();
  rendered.effects[6]();
  calls.fetchSecurityEvents[0].resolve({ state: 'ok', data: { items: [] } });
  calls.fetchSecurityRuns[0].resolve({
    state: 'ok',
    data: { items: [{ run_id: 'run-a1' }] },
  });
  await settle();

  rendered = driver.render(page);
  rendered.effects[7]();
  calls.fetchSecurityTimeline[0].reject(new Error('timeline failed'));
  await settle();
  assert.equal(driver.slots[33].value, 'timeline failed');

  // Resolve a second timeline load so both timeline data and a prior error case are covered.
  rendered = driver.render(page);
  rendered.effects[7]();
  calls.fetchSecurityTimeline[1].resolve({
    state: 'ok',
    data: { items: [{ kind: 'event', id: 'tl-a1' }] },
  });
  await settle();
  assert.deepEqual(driver.slots[30].value, { sessionId: 'session-a', runId: 'run-a1' });
  assert.equal(driver.slots[31].value?.data?.items?.length, 1);

  // Now simulate a time-range change leaving 0 sessions (selectedSessionId -> null).
  driver.slots[26].setter(null);
  rendered = driver.render(page);
  rendered.effects[5]();
  rendered.effects[6]();
  rendered.effects[7]();
  await settle();

  assert.equal(driver.slots[27].value, null, 'securityRuns must clear when selectedSessionId is null');
  assert.equal(driver.slots[28].value, false, 'runsLoading must clear on early return');
  assert.equal(driver.slots[29].value, null, 'runsError must clear on early return');
  assert.equal(driver.slots[30].value, null, 'selectedRunSelection must clear when selectedSessionId is null');
  assert.equal(driver.slots[31].value, null, 'timeline must clear when selectedSessionId is null');
  assert.equal(driver.slots[32].value, false, 'timelineLoading must clear on early return');
  assert.equal(driver.slots[33].value, null, 'timelineError must clear on early return');
  assert.equal(driver.slots[35].value, null, 'sessionEvents must clear on early return');
  assert.equal(driver.slots[36].value, false, 'sessionEventsLoading must clear on early return');
  assert.equal(driver.slots[37].value, null, 'sessionEventsError must clear on early return');
  assert.equal(calls.fetchSecurityTimeline.length, 2, 'must not fetch timeline without a session');
});

test('security observability: switching sessions does not fetch timeline with old runId and clears on empty runs', async () => {
  const { calls, driver, page } = renderSecurityPage();

  driver.slots[2].setter('timeline');
  driver.slots[26].setter('session-a');
  let rendered = driver.render(page);
  rendered.effects[6]();
  calls.fetchSecurityRuns[0].resolve({
    state: 'ok',
    data: { items: [{ run_id: 'run-a1' }] },
  });
  await settle();

  rendered = driver.render(page);
  rendered.effects[7]();
  assert.equal(calls.fetchSecurityTimeline.length, 1);
  calls.fetchSecurityTimeline[0].resolve({
    state: 'ok',
    data: { items: [{ kind: 'event', id: 'tl-a1' }] },
  });
  await settle();

  // Switch from session-a to session-b without manually clearing selectedRunSelection.
  driver.slots[26].setter('session-b');
  rendered = driver.render(page);
  const timelineTabOnSwitch = findElement(rendered.element, (node) => (
    node.props && typeof node.props.setSelectedRunId === 'function'
  ));
  assert.ok(timelineTabOnSwitch, 'TimelineTab must be rendered');
  assert.equal(
    timelineTabOnSwitch.props.selectedRunId,
    null,
    'derived selectedRunId must be null on the first render of a session switch',
  );
  const runsDepsOnSwitch = rendered.effects[6].__deps;
  rendered.effects[6]();
  rendered.effects[7]();

  assert.equal(calls.fetchSecurityRuns.length, 2, 'switching sessions must issue fetchSecurityRuns once for session-b');
  const postSwitchDeps = driver.render(page).effects[6].__deps;
  assert.equal(postSwitchDeps.length, runsDepsOnSwitch.length);
  assert.ok(
    postSwitchDeps.slice(0, -1).every((dep, i) => Object.is(dep, runsDepsOnSwitch[i])),
    'securityRuns effect deps must remain stable across the post-switch re-render',
  );
  assert.equal(
    calls.fetchSecurityTimeline.length,
    1,
    'must not fire fetchSecurityTimeline({ session_id: session-b, run_id: run-a1 })',
  );
  assert.equal(driver.slots[30].value, null, 'stale selectedRunSelection must clear on session switch');
  assert.equal(driver.slots[31].value, null, 'stale timeline must clear on session switch');
  assert.equal(driver.slots[33].value, null, 'stale timelineError must clear on session switch');

  // Session B has 0 runs.
  calls.fetchSecurityRuns[1].resolve({ state: 'ok', data: { items: [] } });
  await settle();
  rendered = driver.render(page);
  rendered.effects[7]();

  assert.equal(driver.slots[30].value, null, 'selectedRunSelection must be null when session B has 0 runs');
  assert.equal(driver.slots[31].value, null, 'timeline must remain null when session B has 0 runs');
  assert.equal(driver.slots[33].value, null, 'timelineError must remain null when session B has 0 runs');
  assert.equal(calls.fetchSecurityTimeline.length, 1, 'no timeline request when session B has 0 runs');
});

test('security observability: viewing timeline from events tab preserves the explicit session and run', async () => {
  const { calls, driver, page } = renderSecurityPage();

  driver.slots[2].setter('timeline');
  driver.slots[26].setter('session-a');
  let rendered = driver.render(page);
  rendered.effects[6]();
  calls.fetchSecurityRuns[0].resolve({
    state: 'ok',
    data: { items: [{ run_id: 'run-a1' }] },
  });
  await settle();

  // Switch to events tab and click View Timeline for (session-b, run-b2).
  driver.slots[2].setter('events');
  rendered = driver.render(page);
  rendered.effects[6]();
  rendered.effects[7]();
  const eventsTab = findElement(rendered.element, (node) => (
    node.props && typeof node.props.onViewTimeline === 'function'
  ));
  assert.ok(eventsTab, 'EventsTab must be rendered');
  eventsTab.props.onViewTimeline('session-b', 'run-b2');

  rendered = driver.render(page);
  assert.equal(driver.slots[2].value, 'timeline');
  assert.equal(driver.slots[26].value, 'session-b');
  assert.deepEqual(driver.slots[30].value, { sessionId: 'session-b', runId: 'run-b2' });
  const timelineTab = findElement(rendered.element, (node) => (
    node.props && typeof node.props.setSelectedRunId === 'function'
  ));
  assert.equal(timelineTab?.props.selectedRunId, 'run-b2');

  // Running the runs effect twice (StrictMode mount -> cleanup -> remount) must
  // still preserve the explicit (session-b, run-b2) selection.
  const firstCleanup = rendered.effects[6]();
  if (typeof firstCleanup === 'function') firstCleanup();
  rendered.effects[6]();
  rendered.effects[7]();
  assert.equal(calls.fetchSecurityTimeline.length, 1, 'must fetch timeline for explicit (session-b, run-b2)');
  assert.equal(calls.fetchSecurityTimeline[0].args[0].session_id, 'session-b');
  assert.equal(calls.fetchSecurityTimeline[0].args[0].run_id, 'run-b2');

  calls.fetchSecurityRuns[2].resolve({
    state: 'ok',
    data: { items: [{ run_id: 'run-b1' }, { run_id: 'run-b2' }] },
  });
  await settle();
  assert.deepEqual(
    driver.slots[30].value,
    { sessionId: 'session-b', runId: 'run-b2' },
    'explicit run-b2 must not be overwritten by run-b1',
  );

  // Selecting another run via TimelineTab binds it to the active session.
  timelineTab.props.setSelectedRunId('run-b1');
  rendered = driver.render(page);
  assert.deepEqual(driver.slots[30].value, { sessionId: 'session-b', runId: 'run-b1' });
  rendered.effects[7]();
  assert.equal(calls.fetchSecurityTimeline.length, 2);
  assert.equal(calls.fetchSecurityTimeline[1].args[0].run_id, 'run-b1');
});

// ─── SkillMetricsPage ─────────────────────────────────────────────────────────
//
// Hook-slot map: 0 startMs · 1 endMs · 2 agentName · 3 agents · 4 granularity
// Effects per render: [loadData, agent-list].

test('skill metrics: an older range agent list must not overwrite the newer range list', async () => {
  const { calls, stubs } = deferredFetchStubs(['fetchSkillMetrics', 'fetchAgentNames']);
  const driver = createHooksDriver();
  const moduleStubs = {
    '../i18n': { useI18n: () => ({ t: (key) => key }) },
    recharts: {
      ...componentStub('BarChart'), ...componentStub('Bar'), ...componentStub('XAxis'),
      ...componentStub('YAxis'), ...componentStub('Tooltip'), ...componentStub('ResponsiveContainer'),
    },
    '../utils/apiClient': { ...stubs },
    '../components/DateTimePicker': componentStub('DateTimePicker'),
  };
  const pageModule = loadPageModule('src/pages/SkillMetricsPage.tsx', moduleStubs, driver);
  const page = pageModule.SkillMetricsPage;
  assert.equal(typeof page, 'function', 'SkillMetricsPage must be a component');
  let rendered = driver.render(page);
  assert.deepEqual(driver.slots[3].value, [], 'slot 3 must be the agents list');

  // Range 1: the effect fires and its response will be slow.
  const cleanup1 = rendered.effects[1]();
  assert.equal(calls.fetchAgentNames.length, 1);

  // Range 2: the user picks a new window; React cleans the previous effect
  // up before running the new one, then the new fetch is issued.
  driver.slots[0].setter(1_000);
  driver.slots[1].setter(2_000);
  rendered = driver.render(page);
  if (typeof cleanup1 === 'function') cleanup1();
  rendered.effects[1]();
  assert.equal(calls.fetchAgentNames.length, 2);
  assert.deepEqual(
    calls.fetchAgentNames[1].args,
    [1_000 * 1_000_000, 2_000 * 1_000_000],
    'the second agent-list fetch must use the new range',
  );

  // The new range answers first, the old range's slow response lands last.
  calls.fetchAgentNames[1].resolve(['beta']);
  calls.fetchAgentNames[0].resolve(['alpha']);
  await settle();
  await settle();

  assert.deepEqual(driver.slots[3].value, ['beta'],
    'the older range response must not overwrite the newer range agent list');
});

test('skill metrics: a failed reload must not keep the previous report', async () => {
  const { calls, stubs } = deferredFetchStubs(['fetchSkillMetrics', 'fetchAgentNames']);
  const driver = createHooksDriver();
  const moduleStubs = {
    '../i18n': { useI18n: () => ({ t: (key) => key }) },
    recharts: {
      ...componentStub('BarChart'), ...componentStub('Bar'), ...componentStub('XAxis'),
      ...componentStub('YAxis'), ...componentStub('Tooltip'), ...componentStub('ResponsiveContainer'),
    },
    '../utils/apiClient': { ...stubs },
    '../components/DateTimePicker': componentStub('DateTimePicker'),
  };
  const pageModule = loadPageModule('src/pages/SkillMetricsPage.tsx', moduleStubs, driver);
  const page = pageModule.SkillMetricsPage;

  // The first load answers with a report for the default window.
  let rendered = driver.render(page);
  const firstLoad = rendered.effects[0]();
  assert.equal(calls.fetchSkillMetrics.length, 1);
  calls.fetchSkillMetrics[0].resolve({ event_count: 7, loads: { total_loads: 1, loads: {} } });
  await firstLoad;
  await settle();
  assert.ok(driver.slots[5].value, 'sanity: the first report must be stored');

  // The agent filter changes (slot 2 is agentName); React re-runs the loader
  // effect and the new request fails.
  driver.slots[2].setter('alpha');
  rendered = driver.render(page);
  const secondLoad = rendered.effects[0]();
  assert.equal(calls.fetchSkillMetrics.length, 2, 'the filter change must re-issue the load');
  calls.fetchSkillMetrics[1].reject(new Error('boom'));
  await secondLoad;
  await settle();

  assert.equal(
    driver.slots[5].value,
    null,
    "a failed reload must not keep the previous agent's/range's report under the new controls",
  );
  assert.equal(driver.slots[7].value, 'boom', 'the error banner must explain the newest failure');
});

function renderSkillMetricsPage() {
  const { calls, stubs } = deferredFetchStubs(['fetchSkillMetrics', 'fetchAgentNames']);
  const driver = createHooksDriver();
  const moduleStubs = {
    '../i18n': { useI18n: () => ({ t: (key) => key }) },
    recharts: {
      ...componentStub('BarChart'), ...componentStub('Bar'), ...componentStub('XAxis'),
      ...componentStub('YAxis'), ...componentStub('Tooltip'), ...componentStub('ResponsiveContainer'),
    },
    '../utils/apiClient': { ...stubs },
    '../components/DateTimePicker': componentStub('DateTimePicker'),
  };
  const pageModule = loadPageModule('src/pages/SkillMetricsPage.tsx', moduleStubs, driver);
  const page = pageModule.SkillMetricsPage;
  assert.equal(typeof page, 'function', 'SkillMetricsPage must be a component');
  const rendered = driver.render(page);
  assert.equal(driver.slots[2].value, '', 'slot 2 must be agentName');
  assert.deepEqual(driver.slots[3].value, [], 'slot 3 must be agents');
  return { calls, driver, page, rendered };
}

test('skill metrics: switching to a range without the selected agent resets to all agents', async () => {
  const { calls, driver, page, rendered: initial } = renderSkillMetricsPage();
  let rendered = initial;

  // Initial range offers alpha and beta; the user selects alpha.
  const cleanup1 = rendered.effects[1]();
  assert.equal(calls.fetchAgentNames.length, 1);
  calls.fetchAgentNames[0].resolve(['alpha', 'beta']);
  await settle();
  rendered = driver.render(page);
  const agentSelect = findElement(rendered.element, (node) => node.type === 'select');
  assert.ok(agentSelect, 'the agent <select> must be rendered');
  agentSelect.props.onChange({ target: { value: 'alpha' } });
  assert.equal(driver.slots[2].value, 'alpha', 'sanity: alpha must be selected');

  // Switching to a range whose agents exclude alpha must reset agentName to ''.
  driver.slots[0].setter(1_000);
  driver.slots[1].setter(2_000);
  rendered = driver.render(page);
  if (typeof cleanup1 === 'function') cleanup1();
  rendered.effects[1]();
  assert.equal(calls.fetchAgentNames.length, 2);
  calls.fetchAgentNames[1].resolve(['beta']);
  await settle();

  assert.deepEqual(driver.slots[3].value, ['beta'], 'agents must update to the new range');
  assert.equal(
    driver.slots[2].value,
    '',
    'selected agent absent from the new range must reset to All agents',
  );

  // Re-rendering with the reconciled selection drives fetchSkillMetrics without agentName.
  rendered = driver.render(page);
  const updatedSelect = findElement(rendered.element, (node) => node.type === 'select');
  assert.equal(updatedSelect.props.value, '', 'the rendered <select> must show All agents');
  rendered.effects[0]();
  assert.equal(calls.fetchSkillMetrics.length, 1);
  assert.deepEqual(
    calls.fetchSkillMetrics[0].args,
    [1_000 * 1_000_000, 2_000 * 1_000_000, undefined, 'day'],
    'subsequent fetchSkillMetrics must omit the removed agentName',
  );
});

test('skill metrics: switching to a range with no agents resets the selected agent', async () => {
  const { calls, driver, page, rendered: initial } = renderSkillMetricsPage();
  let rendered = initial;

  const cleanup1 = rendered.effects[1]();
  calls.fetchAgentNames[0].resolve(['alpha']);
  await settle();
  rendered = driver.render(page);
  const agentSelect = findElement(rendered.element, (node) => node.type === 'select');
  agentSelect.props.onChange({ target: { value: 'alpha' } });
  assert.equal(driver.slots[2].value, 'alpha', 'sanity: alpha must be selected');

  driver.slots[0].setter(3_000);
  driver.slots[1].setter(4_000);
  rendered = driver.render(page);
  if (typeof cleanup1 === 'function') cleanup1();
  rendered.effects[1]();
  calls.fetchAgentNames[1].resolve([]);
  await settle();

  assert.deepEqual(driver.slots[3].value, [], 'agents must update to empty list');
  assert.equal(
    driver.slots[2].value,
    '',
    'selected agent must reset to All agents when the new range has no agents',
  );

  rendered = driver.render(page);
  const updatedSelect = findElement(rendered.element, (node) => node.type === 'select');
  assert.equal(updatedSelect.props.value, '', 'the rendered <select> must show All agents');
  rendered.effects[0]();
  assert.equal(calls.fetchSkillMetrics.length, 1);
  assert.deepEqual(
    calls.fetchSkillMetrics[0].args,
    [3_000 * 1_000_000, 4_000 * 1_000_000, undefined, 'day'],
    'subsequent fetchSkillMetrics must omit agentName when the new range is empty',
  );
});

test('skill metrics: a still-present agent stays selected and a stale range list cannot clobber it', async () => {
  const { calls, driver, page, rendered: initial } = renderSkillMetricsPage();
  let rendered = initial;

  // Initial range populates alpha and the user selects it.
  const cleanup0 = rendered.effects[1]();
  calls.fetchAgentNames[0].resolve(['alpha']);
  await settle();
  rendered = driver.render(page);
  const agentSelect = findElement(rendered.element, (node) => node.type === 'select');
  agentSelect.props.onChange({ target: { value: 'alpha' } });
  assert.equal(driver.slots[2].value, 'alpha', 'sanity: alpha must be selected');

  // Range 1 fires a slow agent-list request that will resolve with a list lacking alpha.
  driver.slots[0].setter(1_000);
  driver.slots[1].setter(2_000);
  rendered = driver.render(page);
  if (typeof cleanup0 === 'function') cleanup0();
  const cleanup1 = rendered.effects[1]();
  assert.equal(calls.fetchAgentNames.length, 2);

  // Range 2 supersedes Range 1 and still includes alpha.
  driver.slots[0].setter(3_000);
  driver.slots[1].setter(4_000);
  rendered = driver.render(page);
  if (typeof cleanup1 === 'function') cleanup1();
  rendered.effects[1]();
  assert.equal(calls.fetchAgentNames.length, 3);

  // Range 2 resolves first with alpha present; Range 1 lands last without alpha.
  calls.fetchAgentNames[2].resolve(['alpha', 'beta']);
  calls.fetchAgentNames[1].resolve(['gamma']);
  await settle();
  await settle();

  assert.deepEqual(
    driver.slots[3].value,
    ['alpha', 'beta'],
    'stale range response must not overwrite the newer agent list',
  );
  assert.equal(
    driver.slots[2].value,
    'alpha',
    'a still-present agent must remain selected and survive a stale range response',
  );

  rendered = driver.render(page);
  rendered.effects[0]();
  assert.equal(calls.fetchSkillMetrics.length, 1);
  assert.deepEqual(
    calls.fetchSkillMetrics[0].args,
    [3_000 * 1_000_000, 4_000 * 1_000_000, 'alpha', 'day'],
    'subsequent fetchSkillMetrics must retain the still-present agentName',
  );
});

test('security overview: a failed card must not keep the previous range payload', async () => {
  const { calls, driver, rendered } = renderSecurityPage();
  const loadOverview = rendered.callbacks[1];

  // First batch: every card answers, with a distinctive sample event.
  const first = loadOverview();
  calls.fetchSecuritySummary[0].resolve({ state: 'ok', data: {} });
  for (let i = 0; i < 4; i += 1) calls.fetchSecurityCountBy[i].resolve({ state: 'ok', data: { items: [] } });
  calls.fetchSecurityEvents[0].resolve({ state: 'ok', data: { items: [{ event_id: 'probe-event' }] } });
  calls.fetchSecuritySessions[0].resolve({ state: 'ok', data: { items: [] } });
  await first;
  await settle();

  const eventsSlot = driver.slots.findIndex(
    (slot) => slot && slot.value && slot.value.data && Array.isArray(slot.value.data.items)
      && slot.value.data.items[0] && slot.value.data.items[0].event_id === 'probe-event',
  );
  assert.ok(eventsSlot >= 0, 'the overview sample must land in some slot');

  // The range changes; every card answers except the event sample.
  const second = loadOverview();
  calls.fetchSecuritySummary[1].resolve({ state: 'ok', data: {} });
  for (let i = 4; i < 8; i += 1) calls.fetchSecurityCountBy[i].resolve({ state: 'ok', data: { items: [] } });
  calls.fetchSecurityEvents[1].reject(new Error('boom'));
  calls.fetchSecuritySessions[1].resolve({ state: 'ok', data: { items: [] } });
  await second;
  await settle();

  assert.equal(
    driver.slots[eventsSlot].value,
    null,
    "a failed card must not show the previous range's events under the new range",
  );
});


// ─── CausalAttributionPanel ──────────────────────────────────────────────────
//
// Hook-slot map: 0 complaint · 1 loading · 2 runError · 3 runCase · 4 runCached
// 5 history · 6 selectedAltIdx · 7 stageIdx · 8 elapsed · 9 requestVersion ref
// 10 runTimer ref · 11 submitted. Slots 2-4 hold raw run values. Rendering
// gates them on the trimmed complaint matching slot 11. Effect per render: [history load + request-version bump].

function findNode(node, predicate) {
  if (node == null || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findNode(child, predicate);
      if (found) return found;
    }
    return null;
  }
  if (predicate(node)) return node;
  if (Array.isArray(node.children)) {
    for (const child of node.children) {
      const found = findNode(child, predicate);
      if (found) return found;
    }
  }
  return null;
}

function renderCausalPanel() {
  const { calls, stubs } = deferredFetchStubs(['runCausalAttribution']);
  const driver = createHooksDriver();
  const navigations = [];
  const navigate = (path) => navigations.push(path);
  class ApiRequestError extends Error {
    constructor(message, status = 400, body = { error: 'llm_not_configured' }) {
      super(message);
      this.status = status;
      this.body = body;
    }
  }
  const moduleStubs = {
    'react-router-dom': { useNavigate: () => navigate },
    '../utils/apiClient': { ...stubs, ApiRequestError },
  };
  const module = loadPageModule('src/components/CausalAttributionPanel.tsx', moduleStubs, driver);
  const panel = module.CausalAttributionPanel;
  assert.equal(typeof panel, 'function', 'CausalAttributionPanel must be a component');
  const rendered = driver.render(panel, {
    sessionId: 'sess-1',
    roundIndex: 0,
    roundLabel: '第 1 轮',
  });
  assert.equal(driver.slots[0].value, '', 'slot 0 must be the complaint field');
  assert.equal(driver.slots[3].value, null, 'slot 3 must be caseData');
  const cleanup = rendered.effects[0](); // mount: load this (session, round)'s history
  return { calls, driver, panel, rendered, ApiRequestError, navigations, cleanup };
}

test('causal results and errors follow the submitted complaint', async () => {
  const previous = global.window;
  global.window = { setInterval: () => 1, clearInterval() {} };
  try {
    const { driver, panel, calls } = renderCausalPanel();
    const render = () => driver.render(panel, { sessionId: 'sess-1', roundIndex: 0 }).element;
    const text = () => elementText(render()).join('');
    const edit = (value) => findNode(render(), n => n.type === 'textarea').props.onChange({ target: { value } });
    const click = (label) => findNode(render(), n => n.type === 'button'
      && elementText(n).join('').includes(label)).props.onClick();

    edit(' A ');
    const a = click('发起归因');
    edit('B');
    const result = { id: 'a', title: 'History A', verdict: 'verdict_A', nodes: [], edges: [], outcome: 'pass' };
    calls.runCausalAttribution[0].resolve({ case: result, cached: true });
    await a;
    assert.doesNotMatch(text(), /verdict_A|已缓存/);
    assert.match(text(), /History A/);

    const b = click('发起归因');
    calls.runCausalAttribution[1].reject(new Error('B_FAILED'));
    await b;
    assert.match(text(), /B_FAILED/);
    assert.doesNotMatch(text(), /verdict_A/);
    click('History A');
    assert.match(text(), /verdict_A/);
    edit(' A ');
    assert.match(text(), /verdict_A/);
    click('引用靠谱吗');
    assert.doesNotMatch(text(), /verdict_A|已缓存/);
    const preset = click('发起归因');
    edit('C');
    calls.runCausalAttribution[2].reject(new Error('PRESET_FAILED'));
    await preset;
    assert.doesNotMatch(text(), /PRESET_FAILED/);
  } finally {
    if (previous === undefined) delete global.window;
    else global.window = previous;
  }
});

test('causal attribution survives storage being denied before mount or after a run', async () => {
  const previousWindow = global.window;
  try {
    for (const deniedAt of ['mount', 'result']) {
      let denied = deniedAt === 'mount';
      const storage = new Map();
      global.window = {
        setInterval: () => 1,
        clearInterval: () => {},
        get localStorage() {
          if (denied) throw new DOMException('Storage is disabled', 'SecurityError');
          return { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) };
        },
      };
      const { driver, panel, calls } = renderCausalPanel();
      driver.slots[0].setter('Check the result');
      const { element } = driver.render(panel, { sessionId: 'sess-1', roundIndex: 0 });
      const button = findNode(element, (node) => node.type === 'button'
        && node.children?.includes('发起归因'));
      const pending = button.props.onClick();
      denied = true;
      const result = { id: 'completed-case', nodes: [], edges: [], outcome: 'pass' };
      calls.runCausalAttribution[0].resolve({ case: result, cached: false });
      await pending;
      assert.equal(driver.slots[3].value, result, `${deniedAt}: retain the completed case`);
      assert.equal(driver.slots[2].value, null, `${deniedAt}: storage is not an attribution failure`);
      assert.equal(driver.slots[1].value, false);
      assert.equal(driver.slots[5].value.length, 1, 'the current result remains in memory');
    }
  } finally {
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
  }
});

test('available causal storage still persists the completed result under its round key', async () => {
  const previousWindow = global.window;
  const storage = new Map();
  try {
    global.window = {
      setInterval: () => 1, clearInterval() {},
      localStorage: { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) },
    };
    const { driver, panel, calls } = renderCausalPanel();
    driver.slots[0].setter('Check this round');
    const { element } = driver.render(panel, { sessionId: 'sess-1', roundIndex: 0 });
    const button = findNode(element, (node) => node.type === 'button' && node.children?.includes('发起归因'));
    const pending = button.props.onClick();
    const result = { id: 'completed', nodes: [], edges: [], outcome: 'pass' };
    calls.runCausalAttribution[0].resolve({ case: result, cached: false });
    await pending;
    assert.equal(storage.size, 1);
    const history = JSON.parse(storage.get('agentsight.causal.history.v3:session:sess-1:r0'));
    assert.equal(history[0].complaint, 'Check this round');
    assert.deepEqual(history[0].caseData, result);
    assert.equal(driver.slots[2].value, null);
  } finally {
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
  }
});

test('clearing causal history still clears the panel when persistent deletion is denied', () => {
  const previousWindow = global.window;
  try {
    global.window = {
      confirm: () => true,
      localStorage: {
        getItem: () => null,
        removeItem: () => { throw new DOMException('Storage is disabled', 'SecurityError'); },
      },
    };
    const { driver, panel } = renderCausalPanel();
    driver.slots[5].setter([{ complaint: 'previous', ranAt: '2026-01-01T00:00:00Z', caseData: { id: 'previous', nodes: [] } }]);
    driver.slots[0].setter('previous');
    const { element } = driver.render(panel, { sessionId: 'sess-1', roundIndex: 0 });
    const clear = findNode(element, (node) => node.type === 'button'
      && node.children?.some(child => typeof child === 'string' && child.includes('清空')));
    assert.ok(clear, 'history exposes its clear action');
    clear.props.onClick({ preventDefault() {} });
    assert.deepEqual(driver.slots[5].value, []);
    assert.equal(driver.slots[3].value, null);
    assert.equal(driver.slots[0].value, '');
  } finally {
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
  }
});

test('causal attribution: an empty round must clear the previous panel state', () => {
  const { driver, panel } = renderCausalPanel();
  driver.slots[0].setter('round 1 complaint');
  driver.slots[1].setter(true);
  driver.slots[2].setter('round 1 error');
  driver.slots[3].setter({
    id: 'case-round-1',
    title: 'round 1',
    verdict: 'round 1 verdict',
    outcome: 'fail',
    nodes: [],
    edges: [],
  });
  driver.slots[4].setter(true);
  driver.slots[6].setter(2);
  driver.slots[7].setter(1);
  driver.slots[8].setter(73);

  const rendered = driver.render(panel, {
    sessionId: 'sess-1',
    roundIndex: 1,
    roundLabel: '第 2 轮',
  });
  rendered.effects[0]();

  assert.equal(driver.slots[0].value, '', 'the complaint must belong to the selected round');
  assert.equal(driver.slots[1].value, false, 'the old loading state must not survive');
  assert.equal(driver.slots[2].value, null, 'the old error must not survive');
  assert.equal(driver.slots[3].value, null, 'the old verdict must not survive');
  assert.equal(driver.slots[4].value, false, 'the old cached flag must not survive');
  assert.deepEqual(driver.slots[5].value, [], 'the empty round must have empty history');
  assert.equal(driver.slots[6].value, null, 'the old alternative selection must not survive');
  assert.equal(driver.slots[7].value, 0, 'the progress stage must reset');
  assert.equal(driver.slots[8].value, 0, 'the elapsed time must reset');
});

test('causal attribution: a run superseded by a round switch must discard its result', async () => {
  // The attribution call takes seconds. If the user switches rounds while it
  // is in flight, the late response used to write its case, cache flag,
  // selected alternative, and history entry unconditionally — rendering the
  // old round's verdict and graph under the new round's label. The run must
  // be bound to the request version of the (session, round) it was started
  // for and drop its result once that version is superseded.
  const previousWindow = global.window;
  const activeTimers = new Set();
  let nextTimer = 1;
  global.window = {
    setInterval: () => {
      const timer = nextTimer;
      nextTimer += 1;
      activeTimers.add(timer);
      return timer;
    },
    clearInterval: (timer) => {
      activeTimers.delete(timer);
    },
  };
  let calls;
  let runPromise;
  try {
    const setup = renderCausalPanel();
    const { driver, panel } = setup;
    calls = setup.calls;

    // Type a complaint and re-render so the run button enables.
    driver.slots[0].setter('这轮引用靠谱吗？');
    let rendered = driver.render(panel, {
      sessionId: 'sess-1',
      roundIndex: 0,
      roundLabel: '第 1 轮',
    });
    const runButton = findNode(
      rendered.element,
      (node) =>
        node.type === 'button'
        && Array.isArray(node.children)
        && node.children.filter((c) => typeof c === 'string').join('').includes('发起归因'),
    );
    assert.ok(runButton, 'the run button must exist');
    assert.equal(typeof runButton.props.onClick, 'function');

    // Round 1's run starts and stays in flight.
    runPromise = runButton.props.onClick();
    assert.equal(calls.runCausalAttribution.length, 1, 'the run must issue one request');
    assert.equal(calls.runCausalAttribution[0].args[0].round_index, 0);
    assert.equal(activeTimers.size, 1, 'the run must start one progress timer');

    // The user switches to round 2 while round 1's attribution is pending.
    rendered = driver.render(panel, {
      sessionId: 'sess-1',
      roundIndex: 1,
      roundLabel: '第 2 轮',
    });
    rendered.effects[0](); // the prop change bumps the request version

    assert.equal(activeTimers.size, 0, 'the round switch must stop the old progress timer');
    assert.equal(driver.slots[0].value, '', 'the old complaint must not leak into round 2');

    // Round 1's slow response lands last with a distinctive case.
    calls.runCausalAttribution[0].resolve({
      case: {
        id: 'case-round-1',
        title: 'round 1',
        verdict: 'round 1 verdict',
        outcome: 'fail',
        nodes: [],
        edges: [],
      },
      cached: false,
    });
    await runPromise;
    await settle();
    await settle();

    assert.equal(
      driver.slots[3].value,
      null,
      "the superseded round's verdict must not render under round 2's label",
    );
    assert.deepEqual(
      driver.slots[5].value,
      [],
      "the superseded run's history entry must not be filed under round 1's replacement",
    );
    assert.equal(driver.slots[1].value, false, 'round 2 must not be left loading by round 1');
  } finally {
    (calls ? calls.runCausalAttribution : []).forEach((call) =>
      call.resolve({ case: null, cached: false }),
    );
    if (runPromise) await runPromise;
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
  }
});

test('causal attribution: missing LLM configuration shows guidance instead of the raw API error', async () => {
  const previousWindow = global.window;
  global.window = { setInterval: () => 1, clearInterval: () => {} };
  let setup;
  let runPromise;
  try {
    setup = renderCausalPanel();
    const { calls, driver, panel, ApiRequestError, navigations } = setup;
    const props = { sessionId: 'sess-1', roundIndex: 0, roundLabel: '第 1 轮' };
    driver.slots[0].setter('这轮不符合预期');
    let rendered = driver.render(panel, props);
    const runButton = findNode(
      rendered.element,
      (node) => node.type === 'button' && elementText(node).join('').includes('发起归因'),
    );
    assert.ok(runButton, 'the run button must exist');

    runPromise = runButton.props.onClick();
    const rawMessage = 'API http://203.0.113.10:7396/api/causal-attribution -> 400: '
      + '{"error":"llm_not_configured","message":"LLM API key not configured"}';
    calls.runCausalAttribution[0].reject(new ApiRequestError(rawMessage));
    await runPromise;

    rendered = driver.render(panel, props);
    const pageText = elementText(rendered.element).join('');
    assert.ok(pageText.includes('当前未配置 LLM，无法发起因果归因'));
    assert.ok(pageText.includes('请先前往「优化设置」填写 API Key 与模型后再试'));
    assert.ok(!pageText.includes(rawMessage), 'the raw URL, status, and JSON must not render');
    assert.ok(!pageText.includes('查看详情'), 'the configuration error needs no debug details');

    const settingsButton = findNode(
      rendered.element,
      (node) => node.type === 'button' && elementText(node).join('') === '前往优化设置',
    );
    assert.ok(settingsButton, 'the guidance must link to optimization settings');
    settingsButton.props.onClick();
    assert.deepEqual(navigations, ['/settings']);
  } finally {
    (setup ? setup.calls.runCausalAttribution : []).forEach((call) =>
      call.resolve({ case: null, cached: false }),
    );
    if (runPromise) await runPromise;
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
  }
});

test('causal attribution: an unrecognized error hides raw API details behind a disclosure', async () => {
  const previousWindow = global.window;
  global.window = { setInterval: () => 1, clearInterval: () => {} };
  let setup;
  let runPromise;
  try {
    setup = renderCausalPanel();
    const { calls, driver, panel, ApiRequestError } = setup;
    const props = { sessionId: 'sess-1', roundIndex: 0, roundLabel: '第 1 轮' };
    driver.slots[0].setter('这轮不符合预期');
    let rendered = driver.render(panel, props);
    const runButton = findNode(
      rendered.element,
      (node) => node.type === 'button' && elementText(node).join('').includes('发起归因'),
    );
    assert.ok(runButton, 'the run button must exist');

    runPromise = runButton.props.onClick();
    const rawMessage = 'API http://203.0.113.10:7396/api/causal-attribution -> 500: '
      + '{"error":"internal_error"}';
    calls.runCausalAttribution[0].reject(
      new ApiRequestError(rawMessage, 500, { error: 'internal_error' }),
    );
    await runPromise;

    rendered = driver.render(panel, props);
    const summary = findNode(
      rendered.element,
      (node) => node.type === 'p' && elementText(node).join('') === '归因失败，请稍后重试。',
    );
    assert.ok(summary, 'only a short failure message is shown by default');

    const disclosure = findNode(rendered.element, (node) => node.type === 'details');
    assert.ok(disclosure, 'debug details must be available on demand');
    assert.equal(disclosure.props.open, undefined, 'debug details must start collapsed');
    assert.ok(elementText(disclosure).join('').includes('查看详情'));
    assert.ok(elementText(disclosure).join('').includes(rawMessage));
    assert.equal(
      findNode(
        rendered.element,
        (node) => node.type === 'button' && elementText(node).join('') === '前往优化设置',
      ),
      null,
      'an unrelated failure must not direct the user to LLM settings',
    );
  } finally {
    (setup ? setup.calls.runCausalAttribution : []).forEach((call) =>
      call.resolve({ case: null, cached: false }),
    );
    if (runPromise) await runPromise;
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
  }
});

// ─── AgentSessionsPage: unchanged poll must not repeat the paid search ───────
//
// Hook-slot map: 0 merged · 6 search · 7 semanticEnabled · 10 semanticError ·
// 12 autoRefresh · 13 loadRequestIdRef. Effects per render: [loadData,
// auto-refresh, optimize-config, clear-semantic, debounce, reset-page].

const sameDeps = (a, b) =>
  a.length === b.length && a.every((dep, i) => Object.is(dep, b[i]));

for (const [ebpfFails, logsFail] of [[false, false], [true, false], [false, true], [true, true]]) {
  test(`agent sessions: independent sources survive ebpf failure=${ebpfFails}, log failure=${logsFail}`, async () => {
    const driver = createHooksDriver();
    const { calls, stubs } = deferredFetchStubs(['fetchSessions', 'fetchTrajectories']);
    const t = (key) => key;
    const page = loadPageModule('src/pages/AgentSessionsPage.tsx', {
      'react-router-dom': { useNavigate: () => () => {} },
      '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US' },
      '../utils/apiClient': stubs,
      '../utils/semanticSearchFilter': loadPageModule('src/utils/semanticSearchFilter.ts', {}),
      '../utils/sessionModel': loadPageModule('src/utils/sessionModel.ts', {}),
      '../components/CopyButton': componentStub('CopyButton'),
    }, driver).AgentSessionsPage;
    const ebpf = [{
      session_id: 'ebpf-session', agent_name: 'fixture', model: 'fixture-model',
      conversation_count: 1, total_input_tokens: 2, total_output_tokens: 3,
      last_seen_ns: Date.now() * 1_000_000,
    }];
    const logs = [{
      session_id: 'collected-session', agent_name: 'fixture', project: '/fixture',
      model_name: 'fixture-model', num_steps: 1, total_prompt_tokens: 2,
      total_completion_tokens: 3, collected_at_ns: Date.now() * 1_000_000,
      start_time: null, end_time: null, is_subagent: false,
      first_user_message: 'retained log prompt',
    }];
    const load = () => driver.render(page).callbacks[0]();
    const initialLoad = load();
    const initialSessionCall = calls.fetchSessions.at(-1);
    const initialLogCall = calls.fetchTrajectories.at(-1);
    assert.equal(initialLogCall.args[0], 1000);
    assert.equal(initialLogCall.args[1], initialSessionCall.args[0]);
    assert.equal(initialLogCall.args[2], initialSessionCall.args[1]);
    assert.ok(initialLogCall.args[1] < initialLogCall.args[2]);
    initialSessionCall.resolve([]);
    initialLogCall.resolve([]);
    await initialLoad;

    const respond = (failEbpf, failLogs) => {
      const sessionCall = calls.fetchSessions.at(-1);
      const logCall = calls.fetchTrajectories.at(-1);
      if (failEbpf) sessionCall.reject(new Error('GenAI store unavailable'));
      else sessionCall.resolve(ebpf);
      if (failLogs) logCall.reject(new Error('collector unavailable'));
      else logCall.resolve(logs);
    };

    const expectedIds = [!ebpfFails && 'ebpf-session', !logsFail && 'collected-session'].filter(Boolean).sort();
    let loading = load();
    respond(ebpfFails, logsFail);
    await loading;
    assert.deepEqual(driver.slots[0].value.map((row) => row.session_id).sort(), expectedIds,
      'the initial query displays every source that succeeded');

    // Populate the previous query first, then change source availability.
    loading = load();
    respond(false, false);
    await loading;
    loading = load();
    respond(ebpfFails, logsFail);
    await loading;

    const tree = driver.render(page).element;
    const rows = driver.slots[0].value;
    assert.deepEqual(rows.map((row) => row.session_id).sort(), expectedIds.sort());
    for (const id of expectedIds) {
      assert.ok(findElement(tree, (node) => node.type === 'tr' && node.props.key === id),
        `${id} remains in the visible table`);
    }
    assert.equal(driver.slots[1].value, false);
    assert.equal(driver.slots[2].value, ebpfFails ? 'GenAI store unavailable' : null);
    if (ebpfFails) {
      assert.ok(elementText(tree).join('').includes('GenAI store unavailable'));
    }

    // An older healthy response must not replace a newer degraded result.
    const older = load();
    const oldEbpf = calls.fetchSessions.at(-1);
    const oldLogs = calls.fetchTrajectories.at(-1);
    loading = load();
    respond(ebpfFails, logsFail);
    await loading;
    oldEbpf.resolve(ebpf);
    oldLogs.resolve(logs);
    await older;
    assert.deepEqual(driver.slots[0].value.map((row) => row.session_id).sort(), expectedIds);
    assert.equal(driver.slots[2].value, ebpfFails ? 'GenAI store unavailable' : null);

    loading = load();
    respond(false, false);
    await loading;
    assert.equal(driver.slots[0].value.length, 2);
    assert.equal(driver.slots[2].value, null);
  });
}

for (const [initialCount, refreshedCount, direction, expectedPage] of [
  [75, 20, '‹', 1],
  [150, 35, '‹', 2],
  [20, 20, '‹', 1],
  [20, 20, '«', 1],
]) {
  test(`agent sessions: ${direction} navigates from the displayed page after ${initialCount} to ${refreshedCount} rows`, async () => {
    const driver = createHooksDriver();
    const { calls, stubs } = deferredFetchStubs(['fetchSessions', 'fetchTrajectories']);
    const t = (key, args) => args ? `${key}:${JSON.stringify(args)}` : key;
    const page = loadPageModule('src/pages/AgentSessionsPage.tsx', {
      'react-router-dom': { useNavigate: () => () => {} },
      '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US' },
      '../utils/apiClient': stubs,
      '../utils/semanticSearchFilter': loadPageModule('src/utils/semanticSearchFilter.ts', {}),
      '../utils/sessionModel': loadPageModule('src/utils/sessionModel.ts', {}),
      '../components/CopyButton': componentStub('CopyButton'),
    }, driver).AgentSessionsPage;
    const render = () => driver.render(page).element;
    const button = (label) => {
      const node = findElement(render(), (item) => item.type === 'button'
        && elementText(item).join('') === label);
      assert.ok(node, `visible ${label} button`);
      return node;
    };
    const summary = () => {
      const node = findElement(render(), (item) => item.type === 'span'
        && elementText(item).join('').startsWith('as.paginationSummary:'));
      return JSON.parse(elementText(node).join('').slice('as.paginationSummary:'.length));
    };
    const refresh = async (count) => {
      const node = findElement(render(), (item) => item.type === 'button'
        && ['common.loading', 'common.refresh'].includes(elementText(item).join('')));
      const loading = node.props.onClick();
      calls.fetchSessions.at(-1).resolve(Array.from({ length: count }, (_, i) => ({
        session_id: `fixture-${i}`, agent_name: 'fixture', model: 'fixture-model',
        conversation_count: 1, total_input_tokens: 2, total_output_tokens: 3,
        last_seen_ns: (Date.now() - i) * 1_000_000,
      })));
      calls.fetchTrajectories.at(-1).resolve([]);
      await loading;
    };

    await refresh(initialCount);
    button('»').props.onClick();
    assert.equal(summary().cur, Math.ceil(initialCount / 15));
    await refresh(refreshedCount);
    assert.equal(summary().cur, Math.ceil(refreshedCount / 15));
    assert.equal(button(direction).props.disabled, false);
    button(direction).props.onClick();
    assert.equal(summary().cur, expectedPage);
    const firstRow = findElement(render(), (item) => item.type === 'tr'
      && typeof item.props?.onClick === 'function');
    assert.equal(firstRow.props.key, `fixture-${(expectedPage - 1) * 15}`);
  });
}

test('agent sessions: an unchanged 10 s poll must not re-issue the semantic search', async () => {
  const { calls, stubs } = deferredFetchStubs([
    'fetchSessions',
    'fetchTrajectories',
    'fetchOptimizeConfig',
    'semanticSearchSessions',
  ]);
  // A stable `t` identity matters: it is a useCallback dependency, and a new
  // function per render would make React rebuild every callback each time.
  const t = (key) => key;
  const driver = createHooksDriver();
  const moduleStubs = {
    'react-router-dom': { useNavigate: () => () => {} },
    '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US' },
    '../utils/apiClient': { ...stubs },
    '../utils/semanticSearchFilter': { applySemanticRanking: (rows) => rows },
    '../utils/sessionModel': { mergeSessions: (ebpf) => ebpf },
    '../components/CopyButton': componentStub('CopyButton'),
  };
  const pageModule = loadPageModule('src/pages/AgentSessionsPage.tsx', moduleStubs, driver);
  const page = pageModule.AgentSessionsPage;
  assert.equal(typeof page, 'function', 'AgentSessionsPage must be a component');

  const realSetTimeout = global.setTimeout;
  const realClearTimeout = global.clearTimeout;
  const realSetInterval = global.setInterval;
  const realClearInterval = global.clearInterval;
  const settle = () => new Promise((resolve) => realSetTimeout(resolve, 0));
  const timers = [];
  const intervals = [];
  const mounted = []; // mounted effect per index: { deps, cleanup }

  // Emulate React: mount runs every effect; afterwards an effect re-runs only
  // when a dependency changed, after running its previous cleanup. Timers and
  // intervals are captured instead of really waiting 500 ms / 10 s.
  const reactRunEffects = (rendered) => {
    rendered.effects.forEach((fn, index) => {
      const deps = fn.__deps;
      const prev = mounted[index];
      if (prev && sameDeps(prev.deps, deps)) return;
      if (prev && typeof prev.cleanup === 'function') prev.cleanup();
      global.setTimeout = (cb) => { timers.push(cb); return timers.length; };
      global.clearTimeout = () => {};
      global.setInterval = (cb) => { intervals.push(cb); return intervals.length; };
      global.clearInterval = () => {};
      let cleanup;
      try {
        cleanup = fn();
      } finally {
        global.setTimeout = realSetTimeout;
        global.clearTimeout = realClearTimeout;
        global.setInterval = realSetInterval;
        global.clearInterval = realClearInterval;
      }
      mounted[index] = { deps, cleanup };
    });
  };

  let rendered = driver.render(page);
  assert.equal(driver.slots[6].value, '', 'slot 6 must be the search input');
  assert.equal(driver.slots[12].value, false, 'slot 12 must be autoRefresh');
  assert.equal(typeof driver.slots[13].value.current, 'number', 'slot 13 must be a request-id ref');
  reactRunEffects(rendered);

  // The initial load resolves with a fixed session set.
  const makeSessions = () => Array.from({ length: 6 }, (_, i) => ({
    session_id: `session-${i}`,
    agent_name: 'claude',
    model: 'm',
    conversation_count: 1,
    total_input_tokens: 10,
    total_output_tokens: 5,
    first_user_query: `question ${i}`,
    last_user_query: `answer ${i}`,
    last_seen_ns: Date.now() * 1_000_000,
  }));
  calls.fetchTrajectories[0].resolve([]);
  calls.fetchSessions[0].resolve(makeSessions());
  calls.fetchOptimizeConfig[0].resolve({ configured: true });
  await settle();
  await settle();

  rendered = driver.render(page);
  assert.equal(driver.slots[7].value, true, 'semantic search must be enabled');
  reactRunEffects(rendered);

  // Turn on auto-refresh: the interval callback becomes tickable by hand.
  driver.slots[12].setter(true);
  rendered = driver.render(page);
  reactRunEffects(rendered);
  assert.equal(intervals.length, 1, 'auto-refresh must register one interval');

  // Type a query: the debounce schedules the LLM call.
  driver.slots[6].setter('find the widget');
  rendered = driver.render(page);
  reactRunEffects(rendered);
  assert.equal(timers.length, 1, 'the query must schedule one debounced search');

  timers[0]();
  assert.equal(calls.semanticSearchSessions.length, 1, 'the debounce must issue one search');
  calls.semanticSearchSessions[0].resolve({
    results: [{ session_id: 'session-0', relevance: 'high' }],
  });
  await settle();
  rendered = driver.render(page);
  reactRunEffects(rendered);

  // Tick the 10 s poll; the server returns the same session set (fresh JSON).
  intervals[0]();
  calls.fetchTrajectories[1].resolve([]);
  calls.fetchSessions[1].resolve(makeSessions());
  await settle();
  await settle();

  const timersBeforePoll = timers.length;
  rendered = driver.render(page);
  reactRunEffects(rendered);
  // A browser would fire whatever the re-armed debounce scheduled.
  if (timers.length > timersBeforePoll) timers[timers.length - 1]();

  assert.ok(calls.fetchSessions.length >= 2, 'sanity: the poll must have reloaded the data');
  assert.equal(
    calls.semanticSearchSessions.length,
    1,
    'an unchanged poll must not re-issue the paid semantic search',
  );
});

// ─── AgentSessionsPage: ranking input changes despite stable candidate ids ──

for (const mutation of ['last_message', 'first_message', 'project', 'unchanged', 'tokens_only']) {
  test(`agent sessions: polling ${mutation} refreshes only changed ranking input`, async () => {
    const { calls, stubs } = deferredFetchStubs([
      'fetchSessions', 'fetchTrajectories', 'fetchOptimizeConfig', 'semanticSearchSessions',
    ]);
    const t = (key) => key;
    const driver = createHooksDriver();
    const page = loadPageModule('src/pages/AgentSessionsPage.tsx', {
      'react-router-dom': { useNavigate: () => () => {} },
      '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US' },
      '../utils/apiClient': stubs,
      '../utils/semanticSearchFilter': loadPageModule('src/utils/semanticSearchFilter.ts', {}),
      '../utils/sessionModel': loadPageModule('src/utils/sessionModel.ts', {}),
      '../components/CopyButton': componentStub('CopyButton'),
    }, driver).AgentSessionsPage;

    const realSetTimeout = global.setTimeout;
    const timers = [];
    const intervals = [];
    const mounted = [];
    const settleRequests = () => new Promise((resolve) => realSetTimeout(resolve, 0));
    const runEffects = (rendered) => {
      const originals = [global.setTimeout, global.clearTimeout, global.setInterval, global.clearInterval];
      global.setTimeout = (callback) => { timers.push(callback); return timers.length; };
      global.clearTimeout = () => {};
      global.setInterval = (callback) => { intervals.push(callback); return intervals.length; };
      global.clearInterval = () => {};
      try {
        rendered.effects.forEach((effect, index) => {
          const previous = mounted[index];
          if (previous && sameDeps(previous.deps, effect.__deps)) return;
          previous?.cleanup?.();
          mounted[index] = { deps: effect.__deps, cleanup: effect() };
        });
      } finally {
        [global.setTimeout, global.clearTimeout, global.setInterval, global.clearInterval] = originals;
      }
    };
    const activeMs = Date.now() - 1_000;
    const sessions = () => Array.from({ length: 6 }, (_, i) => ({
      session_id: `session-${i}`,
      agent_name: 'claude', model: 'fixture', conversation_count: 1,
      first_seen_ns: (activeMs - 60_000) * 1_000_000,
      last_seen_ns: (activeMs - i * 1_000) * 1_000_000,
      total_input_tokens: 10, total_output_tokens: 5,
      first_user_query: `question ${i}`, last_user_query: `answer ${i}`,
    }));
    const logs = (project = 'project-a') => [{
      session_id: 'session-0', schema_version: 'ATIF-v1.7', agent_name: 'claude',
      model_name: 'fixture', num_steps: 1, total_prompt_tokens: null, total_completion_tokens: null,
      start_time: null, end_time: null, first_user_message: null, last_user_message: null,
      project, source: 'claude', is_subagent: false, collected_at_ns: activeMs * 1_000_000,
    }];

    let rendered = driver.render(page);
    assert.equal(driver.slots[6].value, '', 'slot 6 must be the search input');
    assert.equal(driver.slots[12].value, false, 'slot 12 must be autoRefresh');
    runEffects(rendered);
    calls.fetchSessions[0].resolve(sessions());
    calls.fetchTrajectories[0].resolve(logs());
    calls.fetchOptimizeConfig[0].resolve({ configured: true });
    await settleRequests();
    rendered = driver.render(page);
    runEffects(rendered);
    assert.equal(driver.slots[7].value, true, 'the configured search is enabled');

    driver.slots[12].setter(true);
    rendered = driver.render(page);
    runEffects(rendered);
    assert.equal(intervals.length, 1, 'auto-refresh registers one poll');
    const searchInput = findElement(rendered.element, (node) => (
      node.type === 'input' && node.props.placeholder === 'as.searchPlaceholder'
    ));
    assert.ok(searchInput, 'the real search input is rendered');
    searchInput.props.onChange({ target: { value: 'find the widget' } });
    rendered = driver.render(page);
    runEffects(rendered);
    assert.equal(timers.length, 1, 'one debounced search is scheduled');
    timers[0]();
    assert.equal(calls.semanticSearchSessions.length, 1);
    calls.semanticSearchSessions[0].resolve({
      results: [{ session_id: 'session-1', relevance: 'high', reason: 'original match' }],
    });
    await settleRequests();
    rendered = driver.render(page);
    runEffects(rendered);
    assert.ok(elementText(rendered.element).includes('session-1'), 'the original match appears');
    assert.ok(!elementText(rendered.element).includes('session-0'), 'only the ranked row appears');

    intervals[0]();
    const refreshed = sessions();
    if (mutation === 'first_message') refreshed[0].first_user_query = 'review the widget';
    if (mutation === 'last_message') refreshed[0].last_user_query = 'fix the widget parser';
    if (mutation === 'tokens_only') refreshed[0].total_output_tokens = 15;
    calls.fetchSessions[1].resolve(refreshed);
    calls.fetchTrajectories[1].resolve(logs(mutation === 'project' ? 'widget-project' : 'project-a'));
    await settleRequests();
    const before = timers.length;
    rendered = driver.render(page);
    runEffects(rendered);
    if (timers.length > before) timers.at(-1)();

    const changed = !['unchanged', 'tokens_only'].includes(mutation);
    assert.equal(calls.semanticSearchSessions.length, changed ? 2 : 1,
      'only a changed ranking payload must issue another request');
    if (!changed) {
      assert.ok(elementText(driver.render(page).element).includes('session-1'));
      return;
    }
    const initialBody = calls.semanticSearchSessions[0].args[0];
    const updatedBody = calls.semanticSearchSessions[1].args[0];
    assert.deepEqual(initialBody.candidates.map((row) => row.session_id),
      updatedBody.candidates.map((row) => row.session_id), 'candidate IDs and order remain identical');
    assert.equal(updatedBody.candidates[0][mutation], {
      first_message: 'review the widget', last_message: 'fix the widget parser', project: 'widget-project',
    }[mutation]);
    calls.semanticSearchSessions[1].resolve({
      results: [{ session_id: 'session-0', relevance: 'high', reason: 'updated match' }],
    });
    await settleRequests();
    const updated = driver.render(page);
    assert.ok(elementText(updated.element).includes('session-0'), 'the updated ranking appears');
    assert.ok(!elementText(updated.element).includes('session-1'), 'the previous match is replaced');
  });
}

// ─── AtifViewerPage: import vs in-flight load, live input vs loaded id ───────

// The viewer renders rounds through the shared round model extracted into
// src/utils/roundModel.ts, so the page module cannot be instantiated without
// it ("unexpected require ... ../utils/roundModel"). Transpiled from source
// (its only imports are `import type`, erased) so the page still renders
// through the real model rather than a hand-written stand-in.
const roundModel = (() => {
  const module = { exports: {} };
  const fn = new Function('require', 'module', 'exports', transpile('src/utils/roundModel.ts'));
  fn(
    (name) => {
      throw new Error(`roundModel must not require anything at runtime: ${name}`);
    },
    module,
    module.exports,
  );
  return module.exports;
})();

// One user step so the round view (and the causal panel next to it) renders.
const atifDoc = (id) => ({
  schema_version: 'ATIF-v1.0',
  session_id: id,
  steps: [{ step_id: 1, source: 'user', content: 'hello' }],
});

function findElementByType(node, type) {
  if (!node || typeof node !== 'object') return null;
  if (node.type === type) return node;
  for (const child of node.children ?? []) {
    const found = findElementByType(child, type);
    if (found) return found;
  }
  return null;
}

function renderAtifPage() {
  const { calls, stubs } = deferredFetchStubs([
    'fetchAtifBySession',
    'fetchAtifByConversation',
    'fetchTrajectoryAtif',
    'fetchSessionSavings',
  ]);
  const t = (key) => key;
  // One stable URLSearchParams/setter instance, as react-router provides.
  const searchParams = new URLSearchParams();
  const setSearchParams = () => {};
  const panelStub = componentStub('CausalAttributionPanel');
  const driver = createHooksDriver();
  const moduleStubs = {
    'react-router-dom': { useSearchParams: () => [searchParams, setSearchParams] },
    '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US' },
    '../utils/apiClient': { ...stubs },
    '../utils/roundModel': roundModel,
    '../utils/optimizationStrategies': (() => {
      const out = transpile('src/utils/optimizationStrategies.ts');
      const mod = { exports: {} };
      new Function('require', 'module', 'exports', out)(() => ({}), mod, mod.exports);
      return mod.exports;
    })(),
    '../utils/download': (() => {
      const out = transpile('src/utils/download.ts');
      const mod = { exports: {} };
      new Function('require', 'module', 'exports', out)(() => ({}), mod, mod.exports);
      return mod.exports;
    })(),
    '../utils/savings': (() => {
      const out = transpile('src/utils/savings.ts');
      const mod = { exports: {} };
      new Function('require', 'module', 'exports', out)(() => ({}), mod, mod.exports);
      return mod.exports;
    })(),
    '../utils/trajectoryTextFilter': (() => {
      // The page imports the real filter so a query matches the same rounds the
      // browser does; it has no runtime imports of its own.
      const out = transpile('src/utils/trajectoryTextFilter.ts');
      const mod = { exports: {} };
      new Function('require', 'module', 'exports', out)(() => ({}), mod, mod.exports);
      return mod.exports;
    })(),
    '../utils/wsCkpt': { fetchWorkspaceSnapshots: async () => ({}), snapshotsMatchDocument: () => false },
    '../components/SubagentGraph': componentStub('SubagentGraph'),
    '../components/CausalAttributionPanel': panelStub,
    '../components/WorkspaceSnapshotDialog': componentStub('WorkspaceSnapshotDialog'),
    '../utils/trajectoryTree': {
      buildTrajectoryTree: () => null,
      findNodeByPath: () => null,
      findNodeByRef: () => null,
      encodeNodePath: (path) => (Array.isArray(path) ? path.join('/') : ''),
      decodeNodePath: () => [],
    },
  };
  const pageModule = loadPageModule('src/pages/AtifViewerPage.tsx', moduleStubs, driver);
  const page = pageModule.AtifViewerPage;
  assert.equal(typeof page, 'function', 'AtifViewerPage must be a component');
  const rendered = driver.render(page);
  assert.equal(driver.slots[2].value, '', 'slot 2 must be queryId');
  return { calls, driver, rendered, page, panelStub };
}

// The document slot moves when hooks are added, so locate it by content.
const docBySession = (driver, id) => driver.slots.find(
  (slot) => slot && slot.value && typeof slot.value === 'object'
    && slot.value.schema_version && slot.value.session_id === id,
);

test('atif viewer: the causal panel follows the loaded id, not the edited input', async () => {
  const { calls, driver, page, rendered, panelStub } = renderAtifPage();

  const load = rendered.callbacks[3]('session', 'session-a');
  calls.fetchAtifBySession[0].resolve(atifDoc('session-a'));
  await load;
  await settle();
  calls.fetchSessionSavings[0].resolve({ items: [] });

  // The user edits the input without pressing Load.
  driver.slots[2].setter('session-b');
  const rerendered = driver.render(page);

  const panel = findElementByType(rerendered.element, panelStub.CausalAttributionPanel);
  assert.ok(panel, 'the causal panel must render once a document is loaded');
  assert.equal(panel.props.sessionId, 'session-a',
    'editing the input must not retarget attribution at an unloaded id');
  assert.equal(panel.props.idKind, 'session');
});

// ─── ConversationList ─────────────────────────────────────────────────────────
//
// Hook-slot map: 0 startMs · 1 endMs · 2 agentNames · 3 selectedAgent ·
// 4 agentNamesLoading · 5 sessions · 6 loading · 7 error.
// useCallback order: handleResolvedEvent, syncParams, loadAgentNames, runQuery,
//   handleQuery.

test('conversation list: the Query button must use the selected end time, not now', async () => {
  const { calls, stubs } = deferredFetchStubs([
    'fetchSessions',
    'fetchTraces',
    'fetchAgentNames',
    'fetchTimeseries',
    'fetchInterruptionCount',
    'fetchInterruptionStats',
    'fetchInterruptionSessionCounts',
    'fetchInterruptionConversationCounts',
    'fetchLatestEvaluation',
    'fetchTokenSavings',
  ]);
  const driver = createHooksDriver();
  const moduleStubs = {
    'react-router-dom': {
      useNavigate: () => () => {},
      useSearchParams: () => [{ get: () => null }, () => {}],
    },
    recharts: {
      ...componentStub('LineChart'), ...componentStub('Line'), ...componentStub('BarChart'),
      ...componentStub('Bar'), ...componentStub('XAxis'), ...componentStub('YAxis'),
      ...componentStub('CartesianGrid'), ...componentStub('Tooltip'), ...componentStub('Legend'),
      ...componentStub('ResponsiveContainer'),
    },
    '../components/InterruptionBadge': componentStub('InterruptionBadge'),
    '../components/InterruptionPanel': componentStub('InterruptionPanel'),
    '../components/EvaluationBadge': componentStub('EvaluationBadge'),
    '../components/EvaluationPanel': componentStub('EvaluationPanel'),
    '../components/DateTimePicker': componentStub('DateTimePicker'),
    '../components/SessionIdHelp': componentStub('SessionIdHelp'),
    '../components/SessionResourceChart': componentStub('SessionResourceChart'),
    '../components/CopyButton': componentStub('CopyButton'),
    '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en-US' },
    '../utils/datetime': { formatNsPadded: (ns) => String(ns) },
    '../utils/timeseriesBuckets': {
      fillModelBuckets: (data) => data,
      fillTokenBuckets: (data) => data,
    },
    '../utils/apiClient': {
      ...stubs,
      conversationInterruptionKey: (sessionId, conversationId) => `${sessionId}\u0000${conversationId}`,
      UNASSIGNED_INTERRUPTION_BUCKET: '__unassigned__',
    },
  };
  const pageModule = loadPageModule('src/pages/ConversationList.tsx', moduleStubs, driver);
  const page = pageModule.ConversationList;
  assert.equal(typeof page, 'function', 'ConversationList must be a component');
  driver.render(page);
  // Sanity: slots 0/1 are the query time-range state.
  const startMs = driver.slots[0].value;
  assert.equal(typeof startMs, 'number', 'slot 0 must be startMs');

  const selectedEnd = Date.UTC(2024, 0, 2, 3, 4, 5);
  driver.slots[1].setter(selectedEnd);
  const rendered = driver.render(page);
  const handleQuery = rendered.callbacks[4];
  assert.equal(typeof handleQuery, 'function', 'callbacks[4] must be handleQuery');

  void handleQuery();
  assert.equal(driver.slots[1].value, selectedEnd,
    'handleQuery must not overwrite the selected end time');
  assert.equal(calls.fetchSessions.length, 1, 'the query must fetch sessions');
  assert.deepEqual(
    calls.fetchSessions[0].args,
    [startMs * 1_000_000, selectedEnd * 1_000_000],
    'the sessions fetch must carry the selected end time',
  );
});

// ─── InterruptionPanel ────────────────────────────────────────────────────────
//
// Hook-slot map: 0 events · 1 loading · 2 error; useCallback: load.

function collectElements(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) {
    for (const child of node) collectElements(child, out);
    return out;
  }
  if (node.type) out.push(node);
  if (node.children) collectElements(node.children, out);
  return out;
}

test('interruption panel: resolved events are neither counted nor offered Resolve', async () => {
  const payload = [
    {
      interruption_id: 'unresolved-1', resolved: false, severity: 'high',
      interruption_type: 'loop', occurred_at_ns: 1, call_id: null, detail: null,
    },
    {
      interruption_id: 'resolved-1', resolved: true, severity: 'high',
      interruption_type: 'loop', occurred_at_ns: 2, call_id: null, detail: null,
    },
  ];
  const tCalls = [];
  const t = (key, params) => {
    tCalls.push({ key, params });
    return key;
  };
  const driver = createHooksDriver();
  const moduleStubs = {
    '../utils/apiClient': {
      fetchSessionInterruptions: async () => payload,
      fetchConversationInterruptions: async () => payload,
      resolveInterruption: async () => {},
    },
    '../i18n': {
      useI18n: () => ({ t }),
      useLocaleTag: () => 'en-US',
      interruptionTypeKey: () => null,
    },
    '../utils/datetime': { formatNs: (ns) => String(ns) },
  };
  const module = loadPageModule('src/components/InterruptionPanel.tsx', moduleStubs, driver);
  const Panel = module.InterruptionPanel;
  assert.equal(typeof Panel, 'function', 'InterruptionPanel must be a component');

  let rendered = driver.render(Panel, { sessionId: 's1' });
  assert.equal(driver.slots[1].value, true, 'slot 1 must be the loading flag');
  await rendered.callbacks[0]();
  rendered = driver.render(Panel, { sessionId: 's1' });

  const countCall = tCalls.find((call) => call.key === 'comp.interrupt.unresolvedCount');
  assert.ok(countCall, 'the panel must render the unresolved count');
  assert.equal(countCall.params.n, 1, 'only unresolved events may be counted');

  const elements = collectElements(rendered.element);
  const rows = elements.filter(
    (el) => el.props && el.props.event && typeof el.props.onResolved === 'function',
  );
  assert.deepEqual(
    rows.map((el) => el.props.event.interruption_id),
    ['unresolved-1'],
    'resolved events must not get a row',
  );

  // The single row must expose exactly one Resolve affordance.
  const rowDriver = createHooksDriver();
  const rowRender = rowDriver.render(rows[0].type, rows[0].props);
  const resolveButtons = collectElements(rowRender.element).filter(
    (el) => el.props && el.props.title === 'comp.interrupt.markResolvedTitle',
  );
  assert.equal(resolveButtons.length, 1, 'the unresolved row must offer Resolve');
});

// ─── InterruptionPanel: refresh after resolution ───

test('a locale-triggered interruption refresh cannot resurrect a resolved event', async () => {
  const { calls, stubs } = deferredFetchStubs(['fetchSessionInterruptions']);
  let t = (key) => key;
  const driver = createHooksDriver();
  const Panel = loadPageModule('src/components/InterruptionPanel.tsx', {
    '../utils/apiClient': stubs,
    '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US', interruptionTypeKey: () => null },
    '../utils/datetime': { formatNs: String },
  }, driver).InterruptionPanel;
  const props = { sessionId: 'session' };
  const first = { interruption_id: 'first', resolved: false, severity: 'high' };
  const second = { interruption_id: 'second', resolved: false, severity: 'low' };
  driver.render(Panel, props).effects[0]();
  calls.fetchSessionInterruptions[0].resolve([first, second]);
  await settle();
  // Changing language changes t and starts another read while the existing
  // rows still expose their Resolve actions.
  t = (key) => `translated:${key}`;
  const rendered = driver.render(Panel, props);
  rendered.effects[0]();
  const row = collectElements(rendered.element).find((node) => node.props?.event === first);
  assert.ok(row, 'the loaded row is still actionable while refreshing');
  row.props.onResolved(first); // called by the row only after resolve succeeds
  assert.deepEqual(driver.slots[0].value.map((event) => event.interruption_id), ['second']);
  calls.fetchSessionInterruptions[1].resolve([first, second]);
  await settle();
  const visible = collectElements(driver.render(Panel, props).element)
    .filter((node) => node.props?.event).map((node) => node.props.event.interruption_id);
  assert.deepEqual(visible, ['second'], 'the earlier read must not restore the resolved row');
  assert.equal(driver.slots[1].value, false);
});

test('interruption refresh retains unresolved rows and newly arrived events', async () => {
  const { calls, stubs } = deferredFetchStubs(['fetchSessionInterruptions']);
  const driver = createHooksDriver();
  const Panel = loadPageModule('src/components/InterruptionPanel.tsx', {
    '../utils/apiClient': stubs,
    '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en-US', interruptionTypeKey: () => null },
    '../utils/datetime': { formatNs: String },
  }, driver).InterruptionPanel;
  const props = { sessionId: 'session' };
  const first = { interruption_id: 'first', resolved: false };
  const next = { interruption_id: 'new', resolved: false };
  driver.render(Panel, props).effects[0]();
  calls.fetchSessionInterruptions[0].resolve([first]);
  await settle();
  driver.render(Panel, props).effects[0]();
  calls.fetchSessionInterruptions[1].resolve([first, next, { interruption_id: 'done', resolved: true }]);
  await settle();
  assert.deepEqual(driver.slots[0].value.map((event) => event.interruption_id), ['first', 'new']);
});

// ─── SystemAuditPage: process cycles ───

function auditTreeFunctions() {
  // Execute the production pure helpers without mounting the rest of the page.
  const code = transpile('src/pages/SystemAuditPage.tsx');
  const module = { exports: {} };
  new Function('require', 'module', 'exports', `${code}\nmodule.exports.tree = { buildProcessTree, flattenProcessTree };`)(
    () => ({}), module, module.exports,
  );
  return module.exports.tree;
}

test('audit process trees retain all evidence when PID reuse produces a parent cycle', () => {
  const { buildProcessTree, flattenProcessTree } = auditTreeFunctions();
  // PID 40 was a child of the original PID 30. After 30 exits and its PID is
  // reused by a child of 40, a historical PID-only projection has a cycle.
  const evidence = [
    { identity: { pid: 40, ppid: 30 }, event_type: 'taint_transition', event: { label: 'secret' } },
    { identity: { pid: 30, ppid: 40 }, event_type: 'file_action', event: {} },
    { identity: { pid: 50, ppid: 30 }, event_type: 'network_action', event: {} },
    { identity: { pid: 90, ppid: 1 }, event_type: 'file_action', event: {} },
  ];
  const original = JSON.stringify(evidence);
  const tree = buildProcessTree(evidence);
  const flattened = [];
  flattenProcessTree(tree.roots, 0, flattened);
  assert.deepEqual(flattened.map(({ node }) => node.pid).sort((a, b) => a - b), [1, 30, 40, 50, 90]);
  assert.equal(flattened.length, tree.count, 'each counted process must be visible exactly once');
  assert.deepEqual(flattened.find(({ node }) => node.pid === 40).node.labels, ['SECRET']);
  assert.equal(JSON.stringify(evidence), original, 'raw evidence must retain the recorded parents');
});

test('audit process trees handle inherited parent cycles without losing descendants', () => {
  const { buildProcessTree, flattenProcessTree } = auditTreeFunctions();
  const evidence = [[30, 40], [40, 50], [50, 30], [50, 60]].map(([parent, child]) => ({
    identity: { pid: child }, event_type: 'taint_transition',
    event: { transition: 'inherit', source_pid: parent, target_pid: child, label: 'private' },
  }));
  const tree = buildProcessTree(evidence);
  const flat = [];
  flattenProcessTree(tree.roots, 0, flat);
  assert.deepEqual(flat.map(({ node }) => node.pid).sort((a, b) => a - b), [30, 40, 50, 60]);
  assert.equal(flat.length, tree.count);
});

test('audit process trees preserve ordinary parent chains and missing-parent roots', () => {
  const { buildProcessTree, flattenProcessTree } = auditTreeFunctions();
  const tree = buildProcessTree([
    { identity: { pid: 20, ppid: 10 }, event_type: 'file_action', event: {} },
    { identity: { pid: 30, ppid: 20 }, event_type: 'file_action', event: {} },
  ]);
  const flat = [];
  flattenProcessTree(tree.roots, 0, flat);
  assert.deepEqual(flat.map(({ node, depth }) => [node.pid, node.ppid, depth]),
    [[10, null, 0], [20, 10, 1], [30, 20, 2]]);
});

// ─── SystemAuditPage: a list that shrinks under the current offset ───────────
//
// Every list on this page renders its pager only while `total > pageSize` (the
// cases card skips the imported Pagination, the sessions and events tables skip
// the local one). An offset left out of range by a refresh or a narrower filter
// therefore hides its own way back: the server answers the stale offset with an
// empty page and the control that could return to page 1 is gone with it.

const auditCases = (count, first = 0) => Array.from({ length: count }, (_, i) => ({
  case_id: `case-${first + i}`,
  agent_id: 'claude',
  session_id: `session-${first + i}`,
  summary: `rule ${first + i}`,
  severity: 'high',
  risk_score: 50 + i,
  status: 'open',
  blocked: false,
  updated_at_ns: (first + i + 1) * 1_000_000_000,
}));

const auditSessions = (count, first = 0) => Array.from({ length: count }, (_, i) => ({
  session_id: `session-${first + i}`,
  security_event_count: 1,
  first_seen_ns: 1_000_000_000,
  last_seen_ns: 2_000_000_000,
}));

const auditEvents = (count, first = 0) => Array.from({ length: count }, (_, i) => ({
  event_id: `event-${first + i}`,
  event_type: 'exec',
  session_id: `session-${first + i}`,
  pid: 100 + i,
  result: 'ok',
}));

function auditPageHarness() {
  const { calls, stubs } = deferredFetchStubs([
    'fetchAuditSummary',
    'fetchSecurityCases',
    'fetchAuditSessions',
    'fetchAuditEvents',
    'fetchEnforcementBindings',
  ]);
  // A stable `t` identity matters: it is one of the load callback's
  // dependencies, and a fresh function per render would re-issue every load.
  const t = (key) => key;
  const driver = createHooksDriver();
  const moduleStubs = {
    'react-router-dom': {
      useNavigate: () => () => {},
      useSearchParams: () => [new URLSearchParams(), () => {}],
    },
    '../i18n': { useI18n: () => ({ t, locale: 'en-US' }), useLocaleTag: () => 'en-US' },
    '../components/ContainmentDialog': componentStub('ContainmentDialog'),
    '../components/ContainmentLifecycleCard': componentStub('ContainmentLifecycleCard'),
    '../components/Pagination': loadPageModule('src/components/Pagination.tsx', {}, driver),
    '../utils/enforcementMode': {
      effectiveBindingMode: (request) => (request && request.policy_mode) || 'audit',
      firstCorrelatedCaseId: firstCorrelatedCaseIdStub,
    },
    '../utils/ruleReason': { translateRuleReason: (summary) => summary },
    '../utils/apiClient': {
      ...stubs,
      fetchSecurityCase: async () => ({ data: null }),
      reviewSecurityCase: async () => ({}),
    },
  };
  const page = loadPageModule('src/pages/SystemAuditPage.tsx', moduleStubs, driver).SystemAuditPage;
  assert.equal(typeof page, 'function', 'SystemAuditPage must be a component');

  const mounted = [];
  const render = () => {
    const rendered = driver.render(page);
    rendered.effects.forEach((fn, index) => {
      const deps = fn.__deps;
      const prev = mounted[index];
      if (prev && sameDeps(prev.deps, deps)) return;
      if (prev && typeof prev.cleanup === 'function') prev.cleanup();
      mounted[index] = { deps, cleanup: fn() };
    });
    return rendered;
  };

  // load() awaits its five callers in one allSettled, so every reload is
  // answered as a batch.
  const answer = async (payload = {}) => {
    calls.fetchAuditSummary.at(-1).resolve({ data: payload.summary ?? {} });
    calls.fetchSecurityCases.at(-1).resolve({
      data: { items: payload.cases ?? [], total: payload.caseTotal ?? 0 },
    });
    calls.fetchAuditSessions.at(-1).resolve({
      data: { items: payload.sessions ?? [], total: payload.sessionTotal ?? 0 },
    });
    calls.fetchAuditEvents.at(-1).resolve({
      data: { items: payload.events ?? [], total: payload.eventTotal ?? 0, next_offset: null },
    });
    calls.fetchEnforcementBindings.at(-1).resolve({ bindings: [] });
    await settle();
    await settle();
  };
  const lastOffset = (name) => calls[name].at(-1).args[0].offset;
  const text = (rendered) => elementText(rendered.element).join('|');

  // Run a control the page built itself, the way the browser would.
  const clickByText = (rendered, label) => {
    const node = findElement(rendered.element, (el) => el.type === 'button'
      && el.props && typeof el.props.onClick === 'function'
      && elementText(el).join('') === label);
    assert.ok(node, `sanity: the page must render a ${label} control`);
    assert.notEqual(node.props.disabled, true, `sanity: ${label} must be enabled`);
    node.props.onClick();
  };

  // The next-page control of the pager showing `pageSize` rows a page: the
  // imported pager renders without hooks and the local one only reads the i18n
  // stub, so both can be invoked directly to reach the buttons they build.
  const clickPagerNext = (rendered, pageSize) => {
    const pager = findElement(rendered.element, (el) => el.props
      && (el.props.pageSize === pageSize || el.props.limit === pageSize)
      && typeof (el.props.onChange || el.props.onPageChange) === 'function');
    assert.ok(pager, `sanity: ${pageSize} rows a page must render a pager`);
    const buttons = collectElements(pager.type(pager.props)).filter(
      (el) => el.type === 'button' && el.props && el.props.disabled !== true,
    );
    assert.ok(buttons.length, 'sanity: the pager must offer an enabled control');
    buttons[buttons.length - 1].props.onClick();
  };

  return { calls, render, answer, lastOffset, text, clickByText, clickPagerNext };
}

test('system audit: a case list pruned below the current page must reopen on real cases', async () => {
  const h = auditPageHarness();

  let rendered = h.render();
  await h.answer({ cases: auditCases(60), caseTotal: 60 });
  rendered = h.render();
  assert.equal(h.calls.fetchSecurityCases.length, 1, 'sanity: an answered load must not re-issue itself');

  h.clickPagerNext(rendered, 20);
  rendered = h.render();
  assert.equal(h.calls.fetchSecurityCases.length, 2, 'sanity: the next page must reload the list');
  assert.equal(h.lastOffset('fetchSecurityCases'), 20, 'sanity: page 2 is offset 20');
  await h.answer({ cases: auditCases(20, 20), caseTotal: 60 });
  rendered = h.render();
  assert.ok(h.text(rendered).includes('rule 20'), 'sanity: page 2 shows its own cases');

  // The user refreshes, and the case list has been pruned to five since: the
  // server answers the still-requested offset 20 with no rows at all.
  h.clickByText(rendered, 'common.refresh');
  rendered = h.render();
  assert.equal(h.lastOffset('fetchSecurityCases'), 20, 'sanity: Refresh re-uses the current offset');
  await h.answer({ cases: [], caseTotal: 5 });
  rendered = h.render();
  rendered = h.render();

  assert.equal(
    h.lastOffset('fetchSecurityCases'),
    0,
    'a case list that shrank below the current offset must be re-fetched from the first page',
  );
  await h.answer({ cases: auditCases(5), caseTotal: 5 });
  rendered = h.render();
  const text = h.text(rendered);
  assert.ok(!text.includes('audit.cases.empty'), 'the pruned list must not stay on an empty page');
  assert.ok(text.includes('rule 0'), 'the reopened page must show the remaining cases');
});

test('system audit: a session list pruned below the current page must reopen on real sessions', async () => {
  const h = auditPageHarness();

  let rendered = h.render();
  await h.answer({ sessions: auditSessions(60), sessionTotal: 60 });
  h.clickByText(rendered, 'audit.tab.sessions');
  rendered = h.render();
  assert.ok(h.text(rendered).includes('session-0'), 'sanity: the sessions tab lists sessions');

  h.clickPagerNext(rendered, 20);
  rendered = h.render();
  assert.equal(h.lastOffset('fetchAuditSessions'), 20, 'sanity: page 2 is offset 20');
  await h.answer({ sessions: auditSessions(20, 20), sessionTotal: 60 });
  rendered = h.render();
  assert.ok(h.text(rendered).includes('session-20'), 'sanity: page 2 shows its own sessions');

  h.clickByText(rendered, 'common.refresh');
  rendered = h.render();
  await h.answer({ sessions: [], sessionTotal: 5 });
  rendered = h.render();
  rendered = h.render();

  assert.equal(
    h.lastOffset('fetchAuditSessions'),
    0,
    'a session list that shrank below the current offset must be re-fetched from the first page',
  );
  await h.answer({ sessions: auditSessions(5), sessionTotal: 5 });
  rendered = h.render();
  assert.ok(h.text(rendered).includes('session-0'), 'the pruned sessions must stay reachable');
});

test('system audit: an event list pruned below the current page must reopen on real events', async () => {
  const h = auditPageHarness();

  let rendered = h.render();
  await h.answer({ events: auditEvents(60), eventTotal: 60 });
  h.clickByText(rendered, 'audit.tab.events');
  rendered = h.render();
  assert.ok(h.text(rendered).includes('session-0'), 'sanity: the events tab lists its rows');

  h.clickPagerNext(rendered, 50);
  rendered = h.render();
  assert.equal(h.lastOffset('fetchAuditEvents'), 50, 'sanity: page 2 is offset 50');
  await h.answer({ events: auditEvents(10, 50), eventTotal: 60 });
  rendered = h.render();
  assert.ok(h.text(rendered).includes('session-50'), 'sanity: page 2 shows its own events');

  h.clickByText(rendered, 'common.refresh');
  rendered = h.render();
  await h.answer({ events: [], eventTotal: 5 });
  rendered = h.render();
  rendered = h.render();

  assert.equal(
    h.lastOffset('fetchAuditEvents'),
    0,
    'an event list that shrank below the current offset must be re-fetched from the first page',
  );
  await h.answer({ events: auditEvents(5), eventTotal: 5 });
  rendered = h.render();
  assert.ok(h.text(rendered).includes('session-0'), 'the pruned events must stay reachable');
});

// ─── Dead Previous click: the two pagers #7486 names ─────────────────────────
//
// The same asymmetry #7183 fixed on the sessions page: the display clamps the
// page (`safePage` / `clamped`), Next clamps its updater, but Previous
// subtracted from the raw state - so after a list shrink one click only
// decremented the hidden page and the table did not move.

test('optimization history: one previous click moves back from the displayed page after a shrink', async () => {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs(['fetchOptimizeHistory']);
  const t = (key, args) => (args ? `${key}:${JSON.stringify(args)}` : key);
  const module = loadPageModule('src/pages/OptimizationPage.tsx', {
    'react-router-dom': { useParams: () => ({}), useNavigate: () => () => {} },
    recharts: {},
    '../utils/apiClient': { ...stubs, ApiRequestError: class ApiRequestError extends Error {} },
    '../utils/formatDuration': { formatDurationSecs: (value) => String(value) },
    '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en' },
    '../utils/accuracyAttribution': {
      fixLocusDiverges: () => false,
      fixLocusLabel: () => '',
    },
    '../utils/richText': richTextStub,
    '../components/TokenFlameChart': componentStub('TokenFlameChart'),
  }, driver);
  // Without a sessionId the route element is the history list view itself.
  const view = driver.render(module.OptimizationPage).element.type;
  assert.equal(typeof view, 'function', 'the list route must render a component');

  const entry = (i) => ({
    session_id: `fixture-${i}`,
    dimensions: [],
    created_at_ns: i + 1,
    updated_at_ns: i + 1,
  });
  // The history query is effect 0; re-running it is what a shrinking history
  // arrives on (the effect is keyed on the i18n handle, so a locale switch or
  // any refresh re-issues it without resetting the page).
  const query = async (count) => {
    const rendered = driver.render(view);
    rendered.effects[0]();
    calls.fetchOptimizeHistory.at(-1).resolve(Array.from({ length: count }, (_, i) => entry(i)));
    await settle();
    await settle();
  };
  const button = (label) => {
    const node = findElement(driver.render(view).element, (el) => el.type === 'button'
      && elementText(el).join('') === label);
    assert.ok(node, `visible ${label} button`);
    return node;
  };
  const summary = () => {
    const node = findElement(driver.render(view).element, (el) => el.type === 'span'
      && elementText(el).join('').startsWith('opt.history.paginationSummary:'));
    assert.ok(node, 'the pager summary must be rendered');
    return JSON.parse(elementText(node).join('').slice('opt.history.paginationSummary:'.length));
  };

  await query(40);
  assert.equal(summary().page, 1, 'sanity: the list opens on page 1');
  button('»').props.onClick();
  assert.equal(summary().page, 3, 'sanity: 40 rows at 15 a page put the last page at 3');
  await query(20);
  assert.equal(summary().page, 2, 'the shrink clamps the displayed page');
  const previous = button('‹');
  assert.equal(previous.props.disabled, false, 'Previous must be enabled on page 2 of 2');
  previous.props.onClick();
  assert.equal(summary().page, 1, 'one previous click must move the displayed page back by one');
});

test('agent health interruptions: one previous click moves back from the displayed page after a refresh shrinks the list', async () => {
  const t = (key, args) => (args ? `${key}:${JSON.stringify(args)}` : key);
  const { calls, stubs } = deferredFetchStubs(['fetchInterruptions']);
  const driver = createHooksDriver();
  const module = loadPageModule('src/pages/AgentHealthPage.tsx', {
    '../utils/apiClient': {
      ...stubs,
      fetchAgentHealth: async () => [],
      fetchAgentProcessHealth: async () => ({ roots: [], agents: [] }),
      deleteAgentHealth: async () => {},
      restartAgentHealth: async () => {},
      resolveInterruption: async () => {},
      createCredentialBinding: async () => ({}),
      fetchAgentProtectionPreview: async () => ({ paths: [] }),
      fetchEnforcementBindings: async () => ({ bindings: [] }),
      detachEnforcementBinding: async () => {},
      fetchSecurityCases: async () => ({ data: { items: [], total: 0 } }),
      fetchLatencyMetrics: async () => ({}),
    },
    '../i18n': {
      useI18n: () => ({ t }),
      useLocaleTag: () => 'en-US',
      INTERRUPTION_TYPES: [],
      interruptionTypeKey: () => null,
    },
    '../utils/datetime': { formatNs: (ns) => String(ns) },
    '../constants/policyIds': { CREDENTIAL_POLICY_ID: 'policy' },
    '../components/CacheDiagnosisPanel': { CacheDiagnosisPanel: () => null },
  }, driver);

  // The pagination lives in a section the page renders. Take that component out
  // of the page's own tree, then drive it against a cleared slot map: the page
  // itself is never re-rendered, but the section is (its hooks bind to this
  // module's driver, so the element has to come from this same instance).
  const pageTree = driver.render(module.AgentHealthPage).element;
  const section = findElement(pageTree, (el) => typeof el.type === 'function'
    && el.type.name === 'InterruptionSection');
  assert.ok(section, 'the page must render its interruption section');
  driver.slots.length = 0;
  driver._memos.length = 0;
  driver._callbackCache.length = 0;

  const realSetInterval = global.setInterval;
  const realClearInterval = global.clearInterval;
  const intervals = [];
  const mounted = [];
  const sameDeps = (a, b) => a.length === b.length && a.every((dep, i) => Object.is(dep, b[i]));
  const runEffects = (rendered) => {
    rendered.effects.forEach((fn, index) => {
      const deps = fn.__deps;
      const prev = mounted[index];
      if (prev && sameDeps(prev.deps, deps)) return;
      if (prev && typeof prev.cleanup === 'function') prev.cleanup();
      global.setInterval = (cb) => { intervals.push(cb); return intervals.length; };
      global.clearInterval = () => {};
      let cleanup;
      try {
        cleanup = fn();
      } finally {
        global.setInterval = realSetInterval;
        global.clearInterval = realClearInterval;
      }
      mounted[index] = { deps, cleanup };
    });
  };
  const render = () => {
    const rendered = driver.render(section.type, section.props);
    runEffects(rendered);
    return rendered;
  };
  const rows = (count) => Array.from({ length: count }, (_, i) => ({
    interruption_id: `fixture-${i}`,
    resolved: false,
    severity: 'high',
    interruption_type: 'loop',
    occurred_at_ns: i + 1,
    call_id: null,
    detail: null,
  }));
  const button = (label) => {
    const node = findElement(render().element, (el) => el.type === 'button'
      && elementText(el).join('') === label);
    assert.ok(node, `visible ${label} button`);
    return node;
  };
  const summary = () => {
    const node = findElement(render().element, (el) => el.type === 'span'
      && elementText(el).join('').startsWith('common.page:'));
    assert.ok(node, 'the pager summary must be rendered');
    return JSON.parse(elementText(node).join('').slice('common.page:'.length));
  };
  // The 30 s poll is the refresh path the shrunken list arrives on.
  const refresh = async (count) => {
    const before = calls.fetchInterruptions.length;
    intervals.forEach((cb) => cb());
    assert.equal(calls.fetchInterruptions.length, before + 1, 'the poll must re-issue the query');
    calls.fetchInterruptions.at(-1).resolve(rows(count));
    await settle();
    await settle();
  };

  render();
  calls.fetchInterruptions.at(-1).resolve(rows(40));
  await settle();
  await settle();
  assert.equal(summary().cur, 1, 'sanity: the section opens on page 1');
  button('common.last').props.onClick();
  assert.equal(summary().cur, 3, 'sanity: 40 rows at 15 a page put the last page at 3');
  await refresh(20);
  assert.equal(summary().cur, 2, 'the shrink clamps the displayed page');
  const previous = button('common.prev');
  assert.equal(previous.props.disabled, false, 'Previous must be enabled on page 2 of 2');
  previous.props.onClick();
  assert.equal(summary().cur, 1, 'one previous click must move the displayed page back by one');
});

// Filter controls can change without changing the request payload.
async function semanticFilterScenario(mutation, outcome = 'success') {
  const { calls, stubs } = deferredFetchStubs([
    'fetchSessions',
    'fetchTrajectories',
    'fetchOptimizeConfig',
    'semanticSearchSessions',
  ]);
  const driver = createHooksDriver();
  const sameDeps = (a, b) => a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const realSetTimeout = global.setTimeout;
  const settle = () => new Promise((r) => realSetTimeout(r, 0));
  const t = (k) => k;
  const page = loadPageModule(
    'src/pages/AgentSessionsPage.tsx',
    {
      'react-router-dom': { useNavigate: () => () => {} },
      '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US' },
      '../utils/apiClient': stubs,
      '../utils/semanticSearchFilter': loadPageModule('src/utils/semanticSearchFilter.ts', {}),
      '../utils/sessionModel': loadPageModule('src/utils/sessionModel.ts', {}),
      '../components/CopyButton': componentStub('CopyButton'),
    },
    driver,
  ).AgentSessionsPage;
  const timers = new Map();
  let timerId = 0;
  const mounted = [];
  function effects(rendered) {
    const old = [global.setTimeout, global.clearTimeout];
    global.setTimeout = (fn) => {
      timers.set(++timerId, fn);
      return timerId;
    };
    global.clearTimeout = (id) => timers.delete(id);
    try {
      rendered.effects.forEach((effect, i) => {
        if (mounted[i] && sameDeps(mounted[i].deps, effect.__deps)) return;
        mounted[i]?.cleanup?.();
        mounted[i] = { deps: effect.__deps, cleanup: effect() };
      });
    } finally {
      [global.setTimeout, global.clearTimeout] = old;
    }
  }
  function render() {
    const r = driver.render(page);
    effects(r);
    return r;
  }
  function fire() {
    for (const [id, fn] of [...timers]) {
      timers.delete(id);
      fn();
    }
  }
  const active = Date.now() - 1000;
  const sessions = () =>
    Array.from({ length: 6 }, (_, i) => ({
      session_id: `session-${i}`,
      agent_name: 'claude',
      model: 'fixture',
      conversation_count: 1,
      first_seen_ns: (active - 60000) * 1e6,
      last_seen_ns: (active - i * 1000) * 1e6,
      total_input_tokens: 10,
      total_output_tokens: 5,
      first_user_query: `question ${i}`,
      last_user_query: `answer ${i}`,
    }));
  const logs = () =>
    mutation === 'source_changed_candidates'
      ? [
          {
            ...sessions()[0],
            session_id: 'session-0',
            source: 'claude',
            is_subagent: false,
            num_steps: 1,
            collected_at_ns: active * 1e6,
            project: 'fixture',
          },
        ]
      : [];
  render();
  calls.fetchSessions[0].resolve(sessions());
  calls.fetchTrajectories[0].resolve(logs());
  calls.fetchOptimizeConfig[0].resolve({ configured: outcome !== 'unconfigured' });
  await settle();
  let r = render();
  const input = findElement(
    r.element,
    (n) => n.type === 'input' && n.props.placeholder === 'as.searchPlaceholder',
  );
  input.props.onChange({ target: { value: 'find the widget' } });
  render();
  fire();
  assert.equal(calls.semanticSearchSessions.length, outcome === 'unconfigured' ? 0 : 1);
  const original = { results: [{ session_id: 'session-0', relevance: 'high', reason: 'fixture' }] };
  if (outcome === 'failure')
    calls.semanticSearchSessions[0].reject(new Error('fixture unavailable'));
  else if (outcome !== 'pending' && outcome !== 'unconfigured')
    calls.semanticSearchSessions[0].resolve(outcome === 'empty' ? { results: [] } : original);
  await settle();
  r = render();
  assert.equal(driver.slots[8].value, outcome === 'pending');
  assert.equal(Object.keys(driver.slots[9].value).length, outcome === 'success' ? 1 : 0);
  if (mutation === 'agent_same_candidates') {
    findElement(r.element, (n) => n.type === 'select').props.onChange({
      target: { value: 'claude' },
    });
  } else if (mutation === 'range_same_candidates') {
    findElement(
      r.element,
      (n) => n.type === 'button' && elementText(n).includes('as.timePreset.last24h'),
    ).props.onClick();
  } else if (mutation.startsWith('source_')) {
    const label = mutation === 'source_same_candidates' ? 'as.source.ebpf' : 'as.source.log';
    findElement(
      r.element,
      (n) => n.type === 'button' && elementText(n).includes(label),
    ).props.onClick();
  } else if (mutation === 'query_changed') {
    input.props.onChange({ target: { value: 'find something else' } });
  } else if (mutation === 'query_whitespace') {
    input.props.onChange({ target: { value: '  find the widget  ' } });
  } else {
    findElement(
      r.element,
      (n) => n.type === 'button' && elementText(n).includes('common.refresh'),
    ).props.onClick();
  }
  render();
  if (calls.fetchSessions.length > 1) {
    calls.fetchSessions[1].resolve(sessions());
    calls.fetchTrajectories[1].resolve(logs());
    await settle();
    render();
  }
  fire();
  if (calls.semanticSearchSessions.length > 1) {
    calls.semanticSearchSessions[1].resolve(original);
    await settle();
  }
  if (outcome === 'pending') {
    calls.semanticSearchSessions[0].resolve(original);
    await settle();
  }
  r = render();
  const text = elementText(r.element);
  return {
    mutation,
    requests: calls.semanticSearchSessions.length,
    pending_timers: timers.size,
    semantic_loading: driver.slots[8].value,
    matches: Object.keys(driver.slots[9].value),
    spinner_visible: text.includes('AI ...'),
    displayed_session_ids: text.filter((v) => /^session-\d$/.test(v)),
    semantic_error: driver.slots[10].value,
    failure_visible: text.includes('as.semanticSearchFailed'),
    unavailable_visible: text.includes('as.semanticSearchUnavailable'),
  };
}

for (const mutation of [
  'agent_same_candidates',
  'source_same_candidates',
  'range_same_candidates',
  'query_whitespace',
]) {
  for (const outcome of ['success', 'empty', 'failure', 'pending', 'unconfigured']) {
    test(`agent sessions: ${mutation} preserves ${outcome} ranking ownership`, async () => {
      const result = await semanticFilterScenario(mutation, outcome);
      assert.equal(
        result.requests,
        outcome === 'unconfigured' ? 0 : 1,
        'equivalent candidates must not incur another ranking request',
      );
      assert.equal(result.pending_timers, 0, 'no replacement search should be scheduled');
      assert.equal(result.semantic_loading, false, 'a settled request must release the spinner');
      assert.equal(result.spinner_visible, false, 'the real page must stop displaying AI ...');
      assert.equal(result.semantic_error, outcome === 'failure');
      assert.deepEqual(
        result.matches,
        ['success', 'pending'].includes(outcome) ? ['session-0'] : [],
      );
      assert.deepEqual(
        result.displayed_session_ids,
        ['failure', 'unconfigured'].includes(outcome)
          ? Array.from({ length: 6 }, (_, i) => `session-${i}`)
          : ['success', 'pending'].includes(outcome) ? ['session-0'] : [],
      );
      assert.equal(result.failure_visible, outcome === 'failure');
      assert.equal(result.unavailable_visible, outcome === 'unconfigured');
    });
  }
}

test('agent sessions: changing the search terms still issues a fresh ranking request', async () => {
  const result = await semanticFilterScenario('query_changed', 'success');
  assert.equal(result.requests, 2, 'a changed normalized query must re-rank');
  assert.equal(result.pending_timers, 0, 'the second request settles after its debounce');
  assert.equal(result.semantic_loading, false);
  assert.deepEqual(result.matches, ['session-0']);
  assert.equal(result.semantic_error, false);
});

test('agent sessions: changed filters cancel the superseded ranking', async () => {
  const result = await semanticFilterScenario('source_changed_candidates', 'pending');
  assert.equal(result.requests, 1, 'the one-row pool needs no ranking request');
  assert.equal(result.semantic_loading, false);
  assert.deepEqual(result.matches, [], 'a late old result must not repopulate matches');
  assert.deepEqual(result.displayed_session_ids, ['session-0']);
});

// ─── SystemAuditPage: a server-side filter must re-issue the query ───────────
//
// The case list is filtered by the server (`agent_id`, `status`, `blocked` are
// query params), so a filter change has to change the loader's identity - and it
// has to start from the first page, or the narrowed list is asked for a page it
// no longer has.

test('system audit: a case filter change re-queries the list from the first page', async () => {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs([
    'fetchAuditSummary',
    'fetchSecurityCases',
    'fetchAuditSessions',
    'fetchAuditEvents',
    'fetchEnforcementBindings',
  ]);
  const t = (key, args) => (args ? `${key}:${JSON.stringify(args)}` : key);
  const page = loadPageModule('src/pages/SystemAuditPage.tsx', {
    'react-router-dom': {
      useNavigate: () => () => {},
      useSearchParams: () => [new URLSearchParams(), () => {}],
    },
    '../i18n': { useI18n: () => ({ t, locale: 'en-US' }), useLocaleTag: () => 'en-US' },
    '../components/ContainmentDialog': componentStub('ContainmentDialog'),
    '../components/ContainmentLifecycleCard': componentStub('ContainmentLifecycleCard'),
    '../components/Pagination': loadPageModule('src/components/Pagination.tsx', {}, driver),
    '../utils/enforcementMode': {
      effectiveBindingMode: (request) => (request && request.policy_mode) || 'audit',
      firstCorrelatedCaseId: firstCorrelatedCaseIdStub,
    },
    '../utils/ruleReason': { translateRuleReason: (summary) => summary },
    '../utils/apiClient': {
      ...stubs,
      fetchSecurityCase: async () => ({ data: null }),
      reviewSecurityCase: async () => ({}),
    },
  }, driver).SystemAuditPage;
  assert.equal(typeof page, 'function', 'SystemAuditPage must be a component');

  const mounted = [];
  const render = () => {
    const rendered = driver.render(page);
    rendered.effects.forEach((fn, index) => {
      const deps = fn.__deps;
      const prev = mounted[index];
      if (prev && sameDeps(prev.deps, deps)) return;
      if (prev && typeof prev.cleanup === 'function') prev.cleanup();
      mounted[index] = { deps, cleanup: fn() };
    });
    return rendered;
  };
  const fixture = (count, first = 0) => Array.from({ length: count }, (_, i) => ({
    case_id: `case-${first + i}`,
    agent_id: 'claude',
    session_id: `session-${first + i}`,
    summary: `rule ${first + i}`,
    severity: 'high',
    risk_score: 40 + i,
    status: 'open',
    blocked: false,
    updated_at_ns: (first + i + 1) * 1_000_000_000,
  }));
  // load() awaits its five callers in one allSettled, so each reload is answered
  // as a batch.
  const answer = async (payload = {}) => {
    calls.fetchAuditSummary.at(-1).resolve({ data: {} });
    calls.fetchSecurityCases.at(-1).resolve({
      data: { items: payload.items ?? [], total: payload.total ?? 0 },
    });
    calls.fetchAuditSessions.at(-1).resolve({ data: { items: [], total: 0 } });
    calls.fetchAuditEvents.at(-1).resolve({ data: { items: [], total: 0, next_offset: null } });
    calls.fetchEnforcementBindings.at(-1).resolve({ bindings: [] });
    await settle();
    await settle();
  };
  const lastQuery = () => calls.fetchSecurityCases.at(-1).args[0];
  const text = (rendered) => elementText(rendered.element).join('|');

  let rendered = render();
  await answer({ items: fixture(60), total: 60 });
  rendered = render();
  assert.equal(calls.fetchSecurityCases.length, 1, 'sanity: an answered load must not re-issue itself');
  assert.equal(lastQuery().status, undefined, 'sanity: the default filter sends no status');

  // Move to page 2 first, so the offset reset is observable.
  const pager = findElement(rendered.element, (el) => el.props
    && el.props.limit === 20 && typeof el.props.onPageChange === 'function');
  assert.ok(pager, 'sanity: 60 cases must render the pager');
  const pagerButtons = collectElements(pager.type(pager.props)).filter(
    (el) => el.type === 'button' && el.props && el.props.disabled !== true,
  );
  assert.ok(pagerButtons.length, 'sanity: the pager must offer an enabled control');
  pagerButtons[pagerButtons.length - 1].props.onClick();
  rendered = render();
  assert.equal(calls.fetchSecurityCases.length, 2, 'sanity: the next page reloads the list');
  assert.equal(lastQuery().offset, 20, 'sanity: page 2 is offset 20');
  await answer({ items: fixture(20, 20), total: 60 });
  rendered = render();

  // The status filter is server-side: changing it must re-issue the query, and
  // from the first page - keeping offset 20 would ask the narrowed list for a
  // page it does not have.
  const statusSelect = findElement(rendered.element, (el) => el.type === 'select'
    && el.props && el.props.value === 'all');
  assert.ok(statusSelect, 'sanity: the status filter must be rendered');
  statusSelect.props.onChange({ target: { value: 'open' } });
  rendered = render();
  assert.equal(calls.fetchSecurityCases.length, 3, 'a filter change must re-issue the query');
  assert.equal(lastQuery().status, 'open', 'the filter must reach the server');
  assert.equal(lastQuery().offset, 0, 'the re-issued query must start from the first page');
  await answer({ items: fixture(5), total: 5 });
  rendered = render();
  assert.ok(!text(rendered).includes('audit.cases.empty'), 'the filtered page must not be empty');
  assert.ok(text(rendered).includes('rule 0'), 'the filtered page must show its rows');

  // The same rule for the "only blocked" checkbox.
  const blockedBox = findElement(rendered.element, (el) => el.type === 'input'
    && el.props && el.props.type === 'checkbox');
  assert.ok(blockedBox, 'sanity: the blocked checkbox must be rendered');
  blockedBox.props.onChange({ target: { checked: true } });
  rendered = render();
  assert.equal(calls.fetchSecurityCases.length, 4, 'the checkbox must re-issue the query');
  assert.equal(lastQuery().blocked, true, 'the checkbox must reach the server');
  assert.equal(lastQuery().offset, 0, 'the checkbox query must start from the first page');
  await answer({ items: fixture(5), total: 5 });
  rendered = render();

  // And clearing the filters goes back to the unfiltered first page.
  const clearChip = findElement(rendered.element, (el) => el.type === 'button'
    && elementText(el).join('') === '清除筛选');
  assert.ok(clearChip, 'sanity: an active filter must offer the clear control');
  clearChip.props.onClick();
  rendered = render();
  assert.equal(calls.fetchSecurityCases.length, 5, 'clearing the filters must re-issue the query');
  assert.equal(lastQuery().status, undefined, 'cleared: no status is sent');
  assert.equal(lastQuery().blocked, undefined, 'cleared: no blocked flag is sent');
  assert.equal(lastQuery().offset, 0, 'the cleared query must start from the first page');
});

for (const navigation of ['clear', 'select']) {
  for (const outcome of ['success', 'failure']) {
    test(`causal history ${navigation} retires a pending run's ${outcome}`, async () => {
      const previousWindow = global.window;
      const key = 'agentsight.causal.history.v3:session:sess-1:r0';
      const saved = { complaint: 'saved complaint', ranAt: '2026-01-01T00:00:00Z',
        caseData: { id: 'saved', title: 'Saved verdict', nodes: [], edges: [], outcome: 'pass' } };
      const storage = new Map([[key, JSON.stringify([saved])]]);
      const timers = new Map();
      let nextTimer = 0;
      try {
        global.window = {
          confirm: () => true,
          setInterval(fn) { timers.set(++nextTimer, fn); return nextTimer; },
          clearInterval(id) { timers.delete(id); },
          localStorage: { getItem: (k) => storage.get(k), setItem: (k, v) => storage.set(k, v),
            removeItem: (k) => storage.delete(k) },
        };
        const { driver, panel, calls } = renderCausalPanel();
        const render = () => driver.render(panel, { sessionId: 'sess-1', roundIndex: 0 }).element;
        driver.slots[0].setter('new complaint');
        const runButton = findNode(render(), (n) => n.type === 'button' && n.children?.includes('发起归因'));
        const pending = runButton.props.onClick();
        assert.equal(calls.runCausalAttribution.length, 1);
        const action = findNode(render(), (n) => n.type === 'button'
          && (navigation === 'clear' ? n.children?.includes('清空历史')
            : elementText(n).join('').includes('Saved verdict')));
        assert.ok(action && !action.props.disabled, 'history navigation is available during a run');
        action.props.onClick({ preventDefault() {} });
        if (outcome === 'success') calls.runCausalAttribution[0].resolve({
          case: { id: 'obsolete', nodes: [], edges: [], outcome: 'fail' }, cached: false,
        });
        else calls.runCausalAttribution[0].reject(new Error('obsolete attribution failure'));
        await pending;
        assert.equal(driver.slots[3].value?.id ?? null, navigation === 'clear' ? null : 'saved');
        assert.equal(driver.slots[0].value, navigation === 'clear' ? '' : saved.complaint);
        assert.equal(driver.slots[11].value, navigation === 'clear' ? '' : saved.complaint);
        assert.equal(driver.slots[2].value, null);
        assert.equal(driver.slots[1].value, false);
        assert.equal(timers.size, 0);
        assert.equal(storage.get(key), navigation === 'clear' ? undefined : JSON.stringify([saved]));
      } finally {
        if (previousWindow === undefined) delete global.window;
        else global.window = previousWindow;
      }
    });
  }
}

for (const outcome of ['success', 'failure']) {
  test(`causal navigation lets a new run own its timer despite an old ${outcome}`, async () => {
    const previousWindow = global.window;
    const storage = new Map();
    const timers = new Set();
    let timerId = 0;
    try {
      global.window = { confirm: () => true,
        setInterval() { timers.add(++timerId); return timerId; },
        clearInterval(id) { timers.delete(id); },
        localStorage: { getItem: key => storage.get(key), setItem: (k, v) => storage.set(k, v),
          removeItem: key => storage.delete(key) } };
      const { driver, panel, calls, cleanup } = renderCausalPanel();
      const render = () => driver.render(panel, { sessionId: 'sess-1', roundIndex: 0 }).element;
      const saved = { complaint: 'saved', ranAt: '2026-01-01', caseData: { id: 'saved', nodes: [], edges: [] } };
      driver.slots[5].setter([saved]);
      driver.slots[0].setter('old');
      const start = () => findNode(render(), n => n.type === 'button' && n.children?.includes('发起归因')).props.onClick();
      const old = start();
      findNode(render(), n => n.type === 'button' && n.children?.includes('清空历史')).props.onClick({ preventDefault() {} });
      assert.equal(timers.size, 0, 'navigation immediately stops the obsolete progress timer');
      driver.slots[0].setter('new');
      const fresh = start();
      assert.equal(calls.runCausalAttribution.length, 2, 'new run is available without waiting for the old response');
      if (outcome === 'success') calls.runCausalAttribution[0].resolve({ case: saved.caseData, cached: false });
      else calls.runCausalAttribution[0].reject(new Error('old failure'));
      await old;
      assert.equal(driver.slots[1].value, true, 'obsolete finally cannot clear the new loading state');
      assert.equal(driver.slots[2].value, null);
      assert.equal(timers.size, 1, 'new progress timer stays active');
      // Leaving the panel must also retire writes from the newest run.
      cleanup?.();
      calls.runCausalAttribution[1].resolve({ case: { ...saved.caseData, id: 'new' }, cached: false });
      await fresh;
      assert.equal(storage.size, 0, 'unmounted run must not recreate cleared history');
      assert.equal(timers.size, 0);
    } finally {
      if (previousWindow === undefined) delete global.window;
      else global.window = previousWindow;
    }
  });
}

// A resolve acknowledgement also retires reads started before that mutation.
for (const { unresolvedOnly, readOutcome = 'success', actionOutcome = 'success', refresh = 'poll', toggleResolved = false, replacementFirst = false } of [
  { unresolvedOnly: true },
  { unresolvedOnly: false },
  { unresolvedOnly: true, readOutcome: 'error' },
  { unresolvedOnly: true, actionOutcome: 'failure' },
  { unresolvedOnly: true, refresh: 'filter' },
  { unresolvedOnly: true, refresh: 'filter', readOutcome: 'error' },
  { unresolvedOnly: true, refresh: 'filter', toggleResolved: true },
  { unresolvedOnly: false, refresh: 'filter', toggleResolved: true },
  { unresolvedOnly: true, replacementFirst: true },
]) {
  test(`health resolve and older ${refresh}: unresolved=${unresolvedOnly}, read=${readOutcome}, action=${actionOutcome}, toggle=${toggleResolved}, replacementFirst=${replacementFirst}`, async () => {
    const t = (key) => key;
    const { calls, stubs } = deferredFetchStubs(['fetchInterruptions', 'resolveInterruption']);
    const driver = createHooksDriver();
    const module = loadPageModule('src/pages/AgentHealthPage.tsx', {
      '../utils/apiClient': {
        ...stubs,
        fetchAgentHealth: async () => [],
        fetchAgentProcessHealth: async () => ({ roots: [], agents: [] }),
        deleteAgentHealth: async () => {}, restartAgentHealth: async () => {},
        createCredentialBinding: async () => ({}),
        fetchAgentProtectionPreview: async () => ({ paths: [] }),
        fetchEnforcementBindings: async () => ({ bindings: [] }),
        detachEnforcementBinding: async () => {},
        fetchSecurityCases: async () => ({ data: { items: [], total: 0 } }),
        fetchLatencyMetrics: async () => ({}),
      },
      '../i18n': { useI18n: () => ({ t }), useLocaleTag: () => 'en-US',
        INTERRUPTION_TYPES: [], interruptionTypeKey: () => null },
      '../utils/datetime': { formatNs: String },
      '../constants/policyIds': { CREDENTIAL_POLICY_ID: 'policy' },
      '../components/CacheDiagnosisPanel': { CacheDiagnosisPanel: () => null },
    }, driver);
    const page = driver.render(module.AgentHealthPage).element;
    const section = findElement(page, (el) => el.type?.name === 'InterruptionSection');
    assert.ok(section);
    driver.slots.length = driver._memos.length = driver._callbackCache.length = 0;
    const intervals = [];
    const mounted = [];
    const realSetInterval = global.setInterval;
    const realClearInterval = global.clearInterval;
    const render = () => {
      const result = driver.render(section.type, section.props);
      result.effects.forEach((effect, index) => {
        const prev = mounted[index];
        const deps = effect.__deps;
        if (prev && deps.length === prev.deps.length
            && deps.every((v, i) => Object.is(v, prev.deps[i]))) return;
        prev?.cleanup?.();
        global.setInterval = (cb) => { intervals.push(cb); return intervals.length; };
        global.clearInterval = () => {};
        try { mounted[index] = { deps, cleanup: effect() }; }
        finally { global.setInterval = realSetInterval; global.clearInterval = realClearInterval; }
      });
      return result.element;
    };
    const rows = () => {
      const found = [];
      const visit = (node) => {
        if (Array.isArray(node)) return node.forEach(visit);
        if (!node || typeof node !== 'object') return;
        if (node.type?.name === 'InterruptionEventRow') found.push(node);
        visit(node.children);
      };
      visit(render());
      return found;
    };
    const event = (id, resolved = false) => ({ interruption_id: id, resolved,
      severity: 'high', interruption_type: 'loop', occurred_at_ns: 1,
      call_id: null, detail: null });
    render();
    if (!unresolvedOnly) {
      const checkbox = findElement(render(), (el) => el.type === 'input' && el.props.type === 'checkbox');
      checkbox.props.onChange({ target: { checked: false } });
      render();
    }
    calls.fetchInterruptions.at(-1).resolve([event('resolved-locally'), event('unrelated')]);
    await settle();
    const row = rows().find((el) => el.props.event.interruption_id === 'resolved-locally');
    assert.ok(row);
    // Render the real row with independent hook slots, then restore the parent.
    const parentSlots = driver.slots.slice();
    driver.slots.length = 0;
    const rowTree = driver.render(row.type, row.props).element;
    driver.slots.splice(0, driver.slots.length, ...parentSlots);
    const resolveButton = findElement(rowTree, (el) => el.type === 'button'
      && elementText(el).join('') === 'common.resolve');
    assert.ok(resolveButton);
    const oldWindow = global.window;
    global.window = { confirm: () => true };
    let action;
    try { action = resolveButton.props.onClick(); }
    finally { global.window = oldWindow; }
    assert.deepEqual(calls.resolveInterruption.at(-1).args, ['resolved-locally']);
    if (refresh === 'filter') {
      const hours = findElement(render(), (el) => el.type === 'select' && el.props.value === 24);
      assert.ok(hours);
      hours.props.onChange({ target: { value: '1' } });
      if (toggleResolved) {
        const checkbox = findElement(render(), (el) => el.type === 'input' && el.props.type === 'checkbox');
        checkbox.props.onChange({ target: { checked: !unresolvedOnly } });
      }
      render();
    } else {
      intervals.at(-1)();
    }
    const oldPoll = calls.fetchInterruptions.at(-1);
    if (actionOutcome === 'failure') calls.resolveInterruption.at(-1).reject(new Error('fixture action failure'));
    else calls.resolveInterruption.at(-1).resolve();
    await action;
    const replacement = calls.fetchInterruptions.at(-1);
    const activeUnresolvedOnly = toggleResolved ? !unresolvedOnly : unresolvedOnly;
    const freshEvents = [event('unrelated'), event('from-fresh-read')];
    if (!activeUnresolvedOnly) freshEvents.unshift(event('resolved-locally', true));
    if (actionOutcome === 'success') {
      assert.notEqual(replacement, oldPoll, 'successful resolve must replace the invalidated read');
      const params = replacement.args[0];
      assert.equal(params.resolved, activeUnresolvedOnly ? false : undefined);
      assert.equal(params.endNs - params.startNs, (refresh === 'filter' ? 1 : 24) * 3600 * 1_000_000_000,
        'replacement must use the current time filter, even from an older row callback');
      if (refresh === 'filter') {
        assert.ok(elementText(render()).join('').includes('common.loading'),
          'filter loading must wait for replacement data');
      } else {
        const immediate = rows().map((el) => el.props.event);
        assert.ok(!immediate.some((e) => e.interruption_id === 'resolved-locally' && !e.resolved));
        assert.equal(immediate.some((e) => e.interruption_id === 'resolved-locally' && e.resolved),
          !activeUnresolvedOnly, 'all-events view must retain the resolved row immediately');
      }
      if (replacementFirst) {
        replacement.resolve(freshEvents);
        await settle();
      }
    } else {
      assert.equal(replacement, oldPoll, 'failed resolve must not replace a valid read');
    }
    if (readOutcome === 'error') oldPoll.reject(new Error('fixture stale read error'));
    else oldPoll.resolve([event('resolved-locally'), event('unrelated'), event('from-old-poll')]);
    await settle();
    if (actionOutcome === 'success' && !replacementFirst) {
      if (refresh === 'filter') {
        assert.ok(elementText(render()).join('').includes('common.loading'),
          'a retired read must not finish replacement loading');
      } else {
        assert.ok(!rows().some((el) => el.props.event.interruption_id === 'from-old-poll'));
      }
      replacement.resolve(freshEvents);
      await settle();
    }
    const after = rows().map((el) => el.props.event);
    if (actionOutcome === 'failure') {
      assert.ok(after.some((e) => e.interruption_id === 'resolved-locally' && !e.resolved));
      assert.ok(after.some((e) => e.interruption_id === 'from-old-poll'), 'a failed action must not retire a valid read');
    } else {
      assert.ok(!after.some((e) => e.interruption_id === 'resolved-locally' && !e.resolved),
        'an acknowledged resolve must survive an older read');
      assert.ok(!after.some((e) => e.interruption_id === 'from-old-poll'));
      assert.ok(after.some((e) => e.interruption_id === 'from-fresh-read'));
      assert.equal(after.some((e) => e.interruption_id === 'resolved-locally' && e.resolved),
        !activeUnresolvedOnly, 'all-events view must retain the resolved row');
    }
    assert.ok(!elementText(render()).join('').includes('fixture stale read error'));
    if (refresh === 'filter') {
      assert.ok(!elementText(render()).join('').includes('common.loading'), 'replacement filter load must settle');
    }
    assert.ok(after.some((e) => e.interruption_id === 'unrelated'));
    intervals.at(-1)();
    calls.fetchInterruptions.at(-1).resolve([event('new-arrival')]);
    await settle();
    assert.deepEqual(rows().map((el) => el.props.event.interruption_id), ['new-arrival']);
  });
}

function mountAgentHealthSection(sectionName, deferredApiNames) {
  const t = (key, args) => (args ? `${key}:${JSON.stringify(args)}` : key);
  const { calls, stubs } = deferredFetchStubs(deferredApiNames);
  const driver = createHooksDriver();
  const apiStubs = {
    fetchAgentHealth: async () => ({ agents: [], warnings: [] }),
    fetchAgentProcessHealth: async () => ({ agents: [], last_scan_time: 0 }),
    deleteAgentHealth: async () => {},
    restartAgentHealth: async () => ({ ok: true, new_pid: 0, cmd: [] }),
    fetchInterruptions: async () => [],
    resolveInterruption: async () => {},
    createCredentialBinding: async () => ({}),
    fetchAgentProtectionPreview: async () => ({ workspace_path: '', source_paths: [] }),
    fetchEnforcementBindings: async () => ({ bindings: [] }),
    detachEnforcementBinding: async () => {},
    fetchSecurityCases: async () => ({ data: { items: [], total: 0 } }),
    fetchLatencyMetrics: async () => [],
    ...stubs,
  };
  const module = loadPageModule('src/pages/AgentHealthPage.tsx', {
    '../utils/apiClient': apiStubs,
    '../i18n': {
      useI18n: () => ({ t }),
      useLocaleTag: () => 'en-US',
      INTERRUPTION_TYPES: ['loop', 'timeout'],
      interruptionTypeKey: () => null,
    },
    '../utils/datetime': { formatNs: String },
    '../constants/policyIds': { CREDENTIAL_POLICY_ID: 'policy' },
    '../components/CacheDiagnosisPanel': { CacheDiagnosisPanel: () => null },
  }, driver);

  const page = driver.render(module.AgentHealthPage).element;
  const section = findElement(page, (el) => el.type?.name === sectionName);
  assert.ok(section, `AgentHealthPage must render ${sectionName}`);
  driver.slots.length = 0;
  driver._memos.length = 0;
  driver._callbackCache.length = 0;

  const intervals = [];
  const mounted = [];
  const realSetInterval = global.setInterval;
  const realClearInterval = global.clearInterval;
  const sameDeps = (a, b) => a.length === b.length && a.every((v, i) => Object.is(v, b[i]));

  const runEffects = (effects) => {
    effects.forEach((effect, index) => {
      const prev = mounted[index];
      const deps = effect.__deps;
      if (prev && sameDeps(prev.deps, deps)) return;
      prev?.cleanup?.();
      global.setInterval = (cb) => {
        intervals.push(cb);
        return intervals.length;
      };
      global.clearInterval = () => {};
      try {
        mounted[index] = { deps, cleanup: effect() };
      } finally {
        global.setInterval = realSetInterval;
        global.clearInterval = realClearInterval;
      }
    });
  };

  const render = () => {
    const result = driver.render(section.type, section.props);
    runEffects(result.effects);
    return result.element;
  };

  const peek = () => driver.render(section.type, section.props).element;

  const unmount = () => {
    global.clearInterval = () => {};
    try {
      for (let i = 0; i < mounted.length; i += 1) {
        mounted[i]?.cleanup?.();
        mounted[i] = undefined;
      }
    } finally {
      global.clearInterval = realClearInterval;
    }
  };

  return { calls, driver, intervals, render, peek, unmount };
}

function mountProcessCards(t) {
  const ctx = mountAgentHealthSection('AgentStatusSection', [
    'fetchAgentProcessHealth', 'fetchEnforcementBindings', 'fetchSecurityCases',
  ]);
  t.after(ctx.unmount);
  ctx.render();
  const { fetchAgentProcessHealth: scans, fetchEnforcementBindings: bindings,
    fetchSecurityCases: cases } = ctx.calls;
  const flush = () => new Promise(setImmediate);
  const scan = async (pid = 42, others = []) => {
    scans.at(-1).resolve({ agents: [{
      pid, role: 'gateway', agent_name: 'claude', status: 'healthy', ports: [],
      last_check_time: scans.length, latency_ms: 5,
    }, ...others] });
    await flush();
  };
  const card = (name = 'claude') => findElement(ctx.render(),
    el => el.type?.name === 'AgentCard' && el.props.agent.agent_name === name).props;
  const binding = id => ({ bindings: [{
    state: 'enforced', request: { policy_id: 'policy', root_pid: 42, binding_id: id },
  }] });
  const openCase = { data: { items: [{ agent_id: 'claude', status: 'open' }] } };
  return { scan, scans, card, binding, openCase, bindings, cases, flush, poll: ctx.intervals.at(-1) };
}

test('process cards: unrelated gateway churn does not starve slow badge reads', async (t) => {
  const h = mountProcessCards(t);
  const other = { pid: 99, agent_name: 'other', role: 'gateway', status: 'healthy', ports: [] };
  await h.scan(42, [other]);
  h.poll();
  await h.scan();
  h.poll();
  await h.scan(42, [other]);
  const extra = h.binding('gone').bindings[0];
  extra.request.root_pid = other.pid;
  h.bindings[0].resolve({ bindings: [...h.binding('steady').bindings, extra] });
  h.cases[0].resolve({ data: { items: [...h.openCase.data.items, { agent_id: 'other', status: 'open' }] } });
  await h.flush();

  assert.equal(h.card().bindingId, 'steady');
  assert.equal(h.card().pendingCaseCount, 1);
  assert.equal(h.card('other').bindingId, undefined);
  assert.equal(h.card('other').pendingCaseCount, 0);
  assert.equal(h.bindings.length, 1);
  assert.equal(h.cases.length, 1);
});

test('process cards: a replacement starts without the previous snapshot', async (t) => {
  const h = mountProcessCards(t);
  await h.scan();
  h.bindings[0].resolve(h.binding('old'));
  h.cases[0].resolve(h.openCase);
  await h.flush();
  assert.equal(h.card().pendingCaseCount, 1);
  h.poll();
  await h.scan(43);
  assert.equal(h.card().pendingCaseCount, 0);
  h.poll();
  await h.scan();
  assert.equal(h.card().bindingId, undefined);
});

test('process cards: slow badge reads finish across scans without holding up the process list', async (t) => {
  const h = mountProcessCards(t);
  await h.scan();
  h.poll();
  await h.scan();
  assert.equal(h.card().agent.last_check_time, 2);
  h.bindings[0].resolve(h.binding('slow'));
  await h.flush();
  assert.equal(h.card().bindingId, 'slow');
  h.poll();
  await h.scan();
  assert.equal(h.bindings.length, 2, 'completed feed can poll while cases are pending');
  h.cases[0].resolve(h.openCase);
  await h.flush();
  assert.equal(h.card().pendingCaseCount, 1);
  assert.equal(h.cases.length, 1, 'do not overlap case requests');
});

test('process cards: stalled badges expire and cannot replace a successful retry', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = mountProcessCards(t);
  await h.scan();
  t.mock.timers.tick(60_000);
  await h.flush();
  h.poll();
  await h.scan();
  h.bindings[1].resolve(h.binding('retry'));
  h.cases[1].resolve(h.openCase);
  await h.flush();
  h.bindings[0].resolve(h.binding('expired'));
  h.cases[0].resolve({ data: { items: [] } });
  await h.flush();
  assert.equal(h.card().bindingId, 'retry');
  assert.equal(h.card().pendingCaseCount, 1);
  assert.equal(h.bindings[0].args[0].aborted, true);
  assert.equal(h.cases[0].args[1].aborted, true);
});

test('process cards: an explicit change retires both older reads immediately', async (t) => {
  const h = mountProcessCards(t);
  await h.scan();
  h.card().onProtected(42, 'new');
  await h.scan();
  h.bindings[0].resolve(h.binding('old'));
  h.cases[0].resolve(h.openCase);
  await h.flush();
  assert.equal(h.card().bindingId, 'new');
  assert.equal(h.card().pendingCaseCount, 0);
  assert.equal(h.bindings.length, 2);
  assert.equal(h.cases.length, 2);
  assert.equal(h.bindings[0].args[0].aborted, true);
  assert.equal(h.cases[0].args[1].aborted, true);
});

test('process cards: a replacement gateway does not inherit a late badge response', async (t) => {
  const h = mountProcessCards(t);
  await h.scan();
  h.poll();
  await h.scan(43);
  h.cases[0].resolve(h.openCase);
  await h.flush();
  assert.equal(h.card().agent.pid, 43);
  assert.equal(h.card().pendingCaseCount, 0);
  assert.equal(h.cases.length, 2);
  assert.equal(h.cases[0].args[1].aborted, true);
  h.cases[1].resolve(h.openCase);
  await h.flush();
  assert.equal(h.card().pendingCaseCount, 1);
});

for (const [section, api] of [
  ['AgentStatusSection', 'fetchAgentProcessHealth'],
  ['AgentActivitySection', 'fetchAgentHealth'],
]) {
  test(`${section}: slow health reads survive polling ticks`, async (t) => {
    const ctx = mountAgentHealthSection(section, [api]);
    t.after(ctx.unmount);
    ctx.render();
    const reads = ctx.calls[api];
    const poll = ctx.intervals.at(-1);
    poll();
    assert.equal(reads.length, 1);
    assert.equal(reads[0].args[0].signal.aborted, false);
    reads[0].resolve({ agents: [] });
    await settle();
    assert.ok(elementText(ctx.render()).includes('ah.noAgents'));

    poll();
    assert.equal(reads.length, 2, 'polling resumes after a slow response');
    reads[1].reject(new Error('temporary failure'));
    await settle();
    assert.ok(elementText(ctx.render()).includes('ah.noAgents'), 'keep the last snapshot');
  });

  test(`${section}: stalled health reads expire and late results cannot replace a retry`, async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const ctx = mountAgentHealthSection(section, [api]);
    t.after(ctx.unmount);
    ctx.render();
    const reads = ctx.calls[api];
    // Deliberately ignore the abort signal in the transport.
    t.mock.timers.tick(60_000);
    await new Promise(setImmediate);
    assert.equal(reads[0].args[0].signal.aborted, true);
    assert.ok(elementText(ctx.render()).includes('ah.requestFailed'));

    ctx.intervals.at(-1)();
    assert.equal(reads.length, 2);
    reads[1].resolve({ agents: [] });
    await new Promise(setImmediate);
    assert.ok(elementText(ctx.render()).includes('ah.noAgents'));
    reads[0].resolve({
      agents: [{ agent_name: 'stale', role: 'gateway', status: 'healthy', pid: 1, source: 'genai_events' }],
    });
    await new Promise(setImmediate);
    assert.ok(elementText(ctx.peek()).includes('ah.noAgents'));
  });
}

test('health interruptions: slow initial and background reads survive polling ticks', async (t) => {
  const ctx = mountAgentHealthSection('InterruptionSection', ['fetchInterruptions']);
  t.after(ctx.unmount);
  ctx.render();
  const reads = ctx.calls.fetchInterruptions;
  const poll = ctx.intervals.at(-1);
  poll();
  assert.equal(reads.length, 1);
  assert.equal(reads[0].args[0].signal.aborted, false);
  reads[0].resolve([]);
  await settle();
  assert.ok(elementText(ctx.render()).includes('ah.noInterruptionEvents'));

  poll();
  poll();
  assert.equal(reads.length, 2);
  assert.equal(reads[1].args[0].signal.aborted, false);
  reads[1].resolve([{ interruption_id: 'new', resolved: false }]);
  await settle();
  assert.ok(elementText(ctx.render()).includes('ah.unresolvedCount:{"n":1}'));
});

test('health interruptions: a stalled read expires and cannot overwrite the retry', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const ctx = mountAgentHealthSection('InterruptionSection', ['fetchInterruptions']);
  t.after(ctx.unmount);
  ctx.render();
  const reads = ctx.calls.fetchInterruptions;
  t.mock.timers.tick(60_000);
  await new Promise(setImmediate);
  assert.equal(reads[0].args[0].signal.aborted, true);
  assert.ok(elementText(ctx.render()).includes('ah.failedToLoad'));

  ctx.intervals.at(-1)();
  assert.equal(reads.length, 2);
  reads[1].resolve([]);
  await new Promise(setImmediate);
  assert.ok(elementText(ctx.render()).includes('ah.noInterruptionEvents'));
  reads[0].resolve([{ interruption_id: 'stale', resolved: false }]);
  await new Promise(setImmediate);
  assert.ok(elementText(ctx.peek()).includes('ah.noInterruptionEvents'));
});

test('health interruptions: filter-change error clears stale rows while background poll error preserves them', async () => {
  const ctx = mountAgentHealthSection('InterruptionSection', ['fetchInterruptions']);
  const event = (id) => ({
    interruption_id: id,
    resolved: false,
    severity: 'high',
    interruption_type: 'loop',
    occurred_at_ns: 1,
    call_id: null,
    detail: null,
  });
  const rowIds = (tree) => collectElements(tree)
    .filter((el) => el.type?.name === 'InterruptionEventRow')
    .map((el) => el.props.event.interruption_id);

  ctx.render();
  assert.equal(ctx.calls.fetchInterruptions.length, 1);
  ctx.calls.fetchInterruptions[0].resolve([event('initial-24h')]);
  await settle();
  let tree = ctx.render();
  assert.deepEqual(rowIds(tree), ['initial-24h']);
  assert.ok(elementText(tree).includes('ah.unresolvedCount:{"n":1}'));

  // Transient 30 s background poll failure must keep the valid current-filter rows.
  ctx.intervals.at(-1)();
  assert.equal(ctx.calls.fetchInterruptions.length, 2);
  ctx.calls.fetchInterruptions[1].reject(new Error('transient poll blip'));
  await settle();
  tree = ctx.render();
  assert.deepEqual(rowIds(tree), ['initial-24h'], 'background poll error must preserve existing rows');
  assert.ok(!elementText(tree).includes('transient poll blip'));

  // Filter change failure must drop previous-filter rows and display the error.
  const hoursSelect = findElement(tree, (el) => el.type === 'select' && el.props.value === 24);
  assert.ok(hoursSelect);
  hoursSelect.props.onChange({ target: { value: '1' } });
  ctx.render();
  tree = ctx.render();
  assert.equal(ctx.calls.fetchInterruptions.length, 3);
  assert.ok(elementText(tree).includes('common.loading'));
  ctx.calls.fetchInterruptions[2].reject(new Error('1h query failed'));
  await settle();
  tree = ctx.render();
  assert.deepEqual(rowIds(tree), [], 'failed filter change must clear stale rows from the previous filter');
  assert.ok(elementText(tree).includes('1h query failed'), 'failed filter change must surface the error');
  assert.ok(elementText(tree).includes('ah.unresolvedCount:{"n":0}'), 'header count must clear alongside stale rows');

  // Switching to another filter clears the old error and recovers cleanly on success.
  const severitySelect = findElement(
    tree,
    (el) => el.type === 'select' && elementText(el).includes('common.allSeverities'),
  );
  assert.ok(severitySelect);
  severitySelect.props.onChange({ target: { value: 'critical' } });
  ctx.render();
  tree = ctx.render();
  assert.equal(ctx.calls.fetchInterruptions.length, 4);
  assert.ok(!elementText(tree).includes('1h query failed'), 'filter change must clear the prior error');
  ctx.calls.fetchInterruptions[3].resolve([event('critical-1h')]);
  await settle();
  tree = ctx.render();
  assert.deepEqual(rowIds(tree), ['critical-1h']);
  assert.ok(!elementText(tree).includes('1h query failed'));
  ctx.unmount();
});

for (const outcome of ['resolve', 'reject']) {
  test(`health interruptions: filter change and unmount abort in-flight loads and drop late ${outcome}`, async () => {
    const ctx = mountAgentHealthSection('InterruptionSection', ['fetchInterruptions']);
    const tree = ctx.render();
    const firstSignal = ctx.calls.fetchInterruptions[0].args[0].signal;
    assert.ok(firstSignal instanceof AbortSignal && !firstSignal.aborted);

    const hoursSelect = findElement(tree, (el) => el.type === 'select' && el.props.value === 24);
    assert.ok(hoursSelect);
    hoursSelect.props.onChange({ target: { value: '1' } });
    ctx.render();
    assert.equal(firstSignal.aborted, true, 'changing filters must abort the superseded fetch');
    assert.equal(ctx.calls.fetchInterruptions.length, 2);

    const secondSignal = ctx.calls.fetchInterruptions[1].args[0].signal;
    assert.ok(secondSignal instanceof AbortSignal && !secondSignal.aborted);

    ctx.unmount();
    assert.equal(secondSignal.aborted, true, 'unmount must abort the in-flight interruption fetch');
    const snapshot = JSON.stringify(ctx.peek());

    if (outcome === 'resolve') {
      ctx.calls.fetchInterruptions[1].resolve([{
        interruption_id: 'late-after-unmount',
        resolved: false,
        severity: 'high',
        interruption_type: 'loop',
        occurred_at_ns: 1,
        call_id: null,
        detail: null,
      }]);
    } else {
      ctx.calls.fetchInterruptions[1].reject(new Error('late interruption failure'));
    }
    await settle();
    assert.equal(
      JSON.stringify(ctx.peek()),
      snapshot,
      `late interruption ${outcome} after unmount must not mutate state`,
    );
  });
}

for (const outcome of ['resolve', 'reject']) {
  test(`agent status: unmount aborts process health fetch and suppresses post-unmount follow-up fetches (${outcome})`, async () => {
    const ctx = mountAgentHealthSection('AgentStatusSection', [
      'fetchAgentProcessHealth',
      'fetchEnforcementBindings',
      'fetchSecurityCases',
      'fetchLatencyMetrics',
    ]);
    ctx.render();
    assert.equal(ctx.calls.fetchAgentProcessHealth.length, 1);
    assert.equal(ctx.calls.fetchEnforcementBindings.length, 0);
    assert.equal(ctx.calls.fetchSecurityCases.length, 0);

    const healthOpts = ctx.calls.fetchAgentProcessHealth[0].args[0];
    assert.equal(healthOpts.includeClients, true);
    assert.ok(healthOpts.signal instanceof AbortSignal && !healthOpts.signal.aborted);
    const latencySignal = ctx.calls.fetchLatencyMetrics[0].args[3];
    assert.ok(latencySignal instanceof AbortSignal && !latencySignal.aborted);

    ctx.unmount();
    assert.equal(healthOpts.signal.aborted, true, 'unmount must abort in-flight fetchAgentProcessHealth');
    assert.equal(latencySignal.aborted, true, 'unmount must abort in-flight fetchLatencyMetrics');
    const snapshot = JSON.stringify(ctx.peek());

    if (outcome === 'resolve') {
      ctx.calls.fetchAgentProcessHealth[0].resolve({
        agents: [{ pid: 99, agent_name: 'ghost', role: 'gateway', status: 'healthy', ports: [8080], latency_ms: 5, last_check_time: 0 }],
        last_scan_time: 0,
      });
    } else {
      ctx.calls.fetchAgentProcessHealth[0].reject(new Error('post-unmount health error'));
    }
    await settle();
    await settle();

    assert.equal(ctx.calls.fetchEnforcementBindings.length, 0, 'unmounted refresh must never call fetchEnforcementBindings');
    assert.equal(ctx.calls.fetchSecurityCases.length, 0, 'unmounted refresh must never call fetchSecurityCases');
    assert.equal(JSON.stringify(ctx.peek()), snapshot, 'unmounted refresh must not mutate state');
  });
}

test('agent status: StrictMode remount works cleanly and unmount drops pending follow-up responses', async () => {
  const ctx = mountAgentHealthSection('AgentStatusSection', [
    'fetchAgentProcessHealth',
    'fetchEnforcementBindings',
    'fetchSecurityCases',
    'fetchLatencyMetrics',
  ]);
  ctx.render();
  const firstSignal = ctx.calls.fetchAgentProcessHealth[0].args[0].signal;

  // StrictMode cleanup followed by remount before the first poll settles.
  ctx.unmount();
  assert.equal(firstSignal.aborted, true);
  ctx.render();
  assert.equal(ctx.calls.fetchAgentProcessHealth.length, 2);
  const secondSignal = ctx.calls.fetchAgentProcessHealth[1].args[0].signal;
  assert.ok(secondSignal instanceof AbortSignal && !secondSignal.aborted);

  ctx.calls.fetchAgentProcessHealth[0].reject(new Error('StrictMode cleanup abort'));
  ctx.calls.fetchAgentProcessHealth[1].resolve({
    agents: [{ pid: 42, agent_name: 'claude', role: 'gateway', status: 'healthy', ports: [8080], latency_ms: 5, last_check_time: 0 }],
    last_scan_time: 0,
  });
  ctx.calls.fetchLatencyMetrics[1].resolve([]);
  await settle();
  await settle();

  assert.equal(ctx.calls.fetchEnforcementBindings.length, 1);
  assert.equal(ctx.calls.fetchSecurityCases.length, 1);

  // Unmount while the follow-up fetches are still pending; their late results must be dropped.
  ctx.unmount();
  const snapshot = JSON.stringify(ctx.peek());
  ctx.calls.fetchEnforcementBindings[0].resolve({
    bindings: [{ state: 'enforced', request: { policy_id: 'policy', root_pid: 42, binding_id: 'late-binding' } }],
  });
  ctx.calls.fetchSecurityCases[0].resolve({
    data: { items: [{ agent_id: 'claude', status: 'open' }] },
  });
  await settle();
  assert.equal(
    JSON.stringify(ctx.peek()),
    snapshot,
    'late follow-up binding/case responses after unmount must not mutate state',
  );
});

test('agent health page: unmount clears pending toast timers without leaking settled ones', (t) => {
  const realSetTimeout = global.setTimeout;
  const realClearTimeout = global.clearTimeout;
  const scheduled = new Map();
  const cleared = [];
  let nextTimerId = 0;

  global.setTimeout = (fn, ms) => {
    const id = ++nextTimerId;
    scheduled.set(id, { fn, ms });
    return id;
  };
  global.clearTimeout = (id) => {
    cleared.push(id);
    scheduled.delete(id);
  };
  t.after(() => {
    global.setTimeout = realSetTimeout;
    global.clearTimeout = realClearTimeout;
  });

  const driver = createHooksDriver();
  const { AgentHealthPage } = loadPageModule('src/pages/AgentHealthPage.tsx', {
    '../utils/apiClient': {},
    '../i18n': {
      useI18n: () => ({ t: (key) => key }),
      useLocaleTag: () => 'en-US',
      INTERRUPTION_TYPES: [],
      interruptionTypeKey: () => null,
    },
    '../utils/datetime': { formatNs: String },
    '../constants/policyIds': { CREDENTIAL_POLICY_ID: 'policy' },
    '../components/CacheDiagnosisPanel': { CacheDiagnosisPanel: () => null },
  }, driver);

  let rendered = driver.render(AgentHealthPage);
  const cleanup1 = rendered.effects[0]();
  const statusEl = findElement(rendered.element, (el) => el.type?.name === 'AgentStatusSection');
  assert.ok(statusEl && typeof statusEl.props.addToast === 'function');

  statusEl.props.addToast('toast-1');
  statusEl.props.addToast('toast-2');
  assert.equal(scheduled.size, 2);

  const first = scheduled.get(1);
  assert.equal(first.ms, 5000);
  scheduled.delete(1);
  first.fn();
  rendered = driver.render(AgentHealthPage);
  const textAfterFirst = elementText(rendered.element);
  assert.ok(!textAfterFirst.includes('toast-1'));
  assert.ok(textAfterFirst.includes('toast-2'));

  cleanup1();
  assert.deepEqual(cleared, [2]);
  assert.equal(scheduled.size, 0);

  const cleanup2 = driver.render(AgentHealthPage).effects[0]();
  statusEl.props.addToast('toast-3');
  assert.equal(scheduled.size, 1);
  cleanup2();
  assert.deepEqual(cleared, [2, 3]);
  assert.equal(scheduled.size, 0);
});
