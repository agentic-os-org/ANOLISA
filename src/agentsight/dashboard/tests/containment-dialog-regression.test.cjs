const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');
const babel = require('@babel/core');

// Regression tests for ContainmentDialog and ContainmentLifecycleCard state,
// submission concurrency, locale stability, error mapping, and timer lifecycle.
const REAL_SET_TIMEOUT = setTimeout;
const settle = () => new Promise((resolve) => REAL_SET_TIMEOUT(resolve, 0));

const transpile = (relativePath) => babel.transformFileSync(join(process.cwd(), relativePath), {
  presets: [
    ['@babel/preset-env', { targets: { node: 'current' } }],
    ['@babel/preset-typescript', { isTSX: true, allExtensions: true }],
    ['@babel/preset-react', { runtime: 'classic' }],
  ],
}).code;

const DIALOG_CODE = transpile('src/components/ContainmentDialog.tsx');
const CARD_CODE = transpile('src/components/ContainmentLifecycleCard.tsx');
const LIFECYCLE_MOD = (() => {
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', transpile('src/utils/containmentLifecycle.ts'))(
    (name) => { throw new Error(`unexpected require from containmentLifecycle.ts: ${name}`); },
    mod, mod.exports,
  );
  return mod.exports;
})();

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

const makeSpy = (bucket) => (...args) => {
  const d = deferred();
  bucket.push({ args, ...d });
  return d.promise;
};

const depsChanged = (prev, next) => !prev || !next || prev.length !== next.length
  || prev.some((val, i) => !Object.is(val, next[i]));

function createReactDriver() {
  const slots = [];
  let cursor = 0;
  let pendingEffects = [];

  const hooks = {
    useState(initial) {
      const idx = cursor++;
      if (!(idx in slots)) {
        const slot = {
          value: typeof initial === 'function' ? initial() : initial,
          setter(next) { slot.value = typeof next === 'function' ? next(slot.value) : next; },
        };
        slots[idx] = slot;
      }
      return [slots[idx].value, slots[idx].setter];
    },
    useRef(initial) {
      const idx = cursor++;
      if (!(idx in slots)) slots[idx] = { current: initial };
      return slots[idx];
    },
    useEffect(fn, deps) {
      const idx = cursor++;
      const prev = slots[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        pendingEffects.push({ idx, fn, deps, prevCleanup: prev?.cleanup });
      }
    },
    useMemo(factory, deps) {
      const idx = cursor++;
      const prev = slots[idx];
      if (!prev || depsChanged(prev.deps, deps)) slots[idx] = { value: factory(), deps };
      return slots[idx].value;
    },
    useCallback(fn, deps) { return hooks.useMemo(() => fn, deps); },
  };

  function runRender(Component, props = {}, strict = false) {
    cursor = 0;
    pendingEffects = [];
    const element = Component(props);
    const batch = pendingEffects.slice();
    pendingEffects = [];
    for (const e of batch) if (typeof e.prevCleanup === 'function') e.prevCleanup();
    for (const e of batch) slots[e.idx] = { deps: e.deps, cleanup: e.fn() };
    if (strict) {
      for (const e of batch) if (typeof slots[e.idx]?.cleanup === 'function') slots[e.idx].cleanup();
      for (const e of batch) slots[e.idx] = { deps: e.deps, cleanup: e.fn() };
    }
    return element;
  }

  return {
    hooks,
    render: (Component, props = {}) => runRender(Component, props, false),
    renderStrictMount: (Component, props = {}) => runRender(Component, props, true),
    unmount() {
      for (const slot of slots) {
        if (slot && 'deps' in slot && typeof slot.cleanup === 'function') {
          const cleanup = slot.cleanup;
          slot.cleanup = undefined;
          cleanup();
        }
      }
    },
  };
}

const FRAGMENT = Symbol.for('react.fragment');
const createElement = (type, props, ...children) => ({ type, props: props || {}, children: children.flat(Infinity) });
const makeReactStub = (driver) => {
  const api = { Fragment: FRAGMENT, createElement, ...driver.hooks };
  return { __esModule: true, ...api, default: api };
};

class FakeHTMLElement { focus() { this.focusCount = (this.focusCount || 0) + 1; } }
class SecurityApiClientError extends Error {
  constructor(status, error) {
    super(error.message);
    Object.assign(this, { name: 'SecurityApiClientError', status, code: error.code, retryable: Boolean(error.retryable) });
  }
}
class EnforcementApiError extends Error {
  constructor(status, code, message, retryable) {
    super(message);
    Object.assign(this, { name: 'EnforcementApiError', status, code, retryable: Boolean(retryable) });
  }
}

const enforcementSupportsContainment = (health) => health?.ready === true
  && health.capabilities.credential_enforce && health.capabilities.policy_handoff;
const containmentTargetCandidates = (plan, health) => (
  plan.original_target_valid && plan.original_target ? [plan.original_target]
    : health?.ready === true && health.capabilities.alternate_pid_retarget === true ? plan.candidates : []
);
const defaultContainmentTargetPid = (plan, health) => {
  const candidates = containmentTargetCandidates(plan, health);
  return candidates.length === 1 ? candidates[0].root_pid : null;
};

function walk(node, out = []) {
  if (node == null || typeof node === 'boolean') return out;
  if (Array.isArray(node)) { node.forEach((child) => walk(child, out)); return out; }
  if (typeof node !== 'object') return out;
  out.push(node);
  if (Array.isArray(node.children)) walk(node.children, out);
  return out;
}

const textOf = (node) => walk(node)
  .flatMap((item) => (Array.isArray(item.children) ? item.children : []))
  .filter((child) => typeof child === 'string' || typeof child === 'number')
  .map(String).join('');

const find = (tree, predicate) => walk(tree).find(predicate);
const findAll = (tree, predicate) => walk(tree).filter(predicate);
const findButton = (tree, label) => find(tree, (n) => n.type === 'button' && textOf(n) === label);
const selectOf = (tree) => find(tree, (n) => n.type === 'select' && n.props.id === 'containment-target');
const radiosOf = (tree) => findAll(tree, (n) => n.type === 'input' && n.props.type === 'radio');
const alertText = (tree) => textOf(find(tree, (n) => n.props.role === 'alert'));

const READY_HEALTH = {
  ready: true, backend: 'kernel', message: null,
  capabilities: {
    credential_observe: true, credential_audit: true, credential_enforce: true,
    policy_handoff: true, alternate_pid_retarget: true, test_development: false,
  },
};

const makePlan = (overrides = {}) => ({
  case_id: 'case-1', source_path: '/workspace/.env', original_target_valid: true,
  original_target: { agent_id: 'agent-1', root_pid: 42, process_start_time: 100, display_name: 'agent-one' },
  candidates: [], default_duration_secs: 900, min_duration_secs: 60, max_duration_secs: 86400,
  existing_action: null, ...overrides,
});

const makeAction = (overrides = {}) => ({
  action_id: 'act-1', case_id: 'case-1', binding_id: 'bind-1', agent_id: 'agent-1',
  root_pid: 42, process_start_time: 100, duration_secs: 900, expires_at_ns: null,
  lifecycle_state: 'active', blocked_at_ns: null, requested_by: 'operator',
  failure_stage: null, failure_summary: null, attempt_count: 1, next_retry_at_ns: null,
  created_at_ns: 1_000_000_000, updated_at_ns: 1_000_000_000, ...overrides,
});

const CARD_PROPS = { loading: false, error: false, canUpgrade: true, reviewing: false, onUpgrade() {}, onResolve() {} };

function loadContainmentDialog() {
  const driver = createReactDriver();
  const calls = { fetchContainmentPlan: [], fetchEnforcementHealth: [], containSecurityCase: [] };
  let localePrefix = 'en';
  let currentT = (key) => `${localePrefix}:${key}`;
  const documentStub = { activeElement: null };
  const apiStub = {
    containmentTargetCandidates, defaultContainmentTargetPid, enforcementSupportsContainment,
    SecurityApiClientError, EnforcementApiError,
    fetchContainmentPlan: makeSpy(calls.fetchContainmentPlan),
    fetchEnforcementHealth: makeSpy(calls.fetchEnforcementHealth),
    containSecurityCase: makeSpy(calls.containSecurityCase),
  };
  const module = { exports: {} };
  const reactStub = makeReactStub(driver);
  new Function('require', 'module', 'exports', 'document', 'HTMLElement', DIALOG_CODE)(
    (name) => {
      if (name === 'react') return reactStub;
      if (name === '../utils/apiClient') return apiStub;
      if (name === '../i18n') return { useI18n: () => ({ t: currentT }), useLocaleTag: () => (localePrefix === 'en' ? 'en-US' : 'zh-CN') };
      throw new Error(`unexpected require from ContainmentDialog.tsx: ${name}`);
    },
    module, module.exports, documentStub, FakeHTMLElement,
  );
  return {
    Component: module.exports.ContainmentDialog, driver, calls, documentStub,
    setLocale(prefix) { localePrefix = prefix; currentT = (key) => `${prefix}:${key}`; },
  };
}

function loadContainmentLifecycleCard() {
  const driver = createReactDriver();
  const module = { exports: {} };
  const reactStub = makeReactStub(driver);
  new Function('require', 'module', 'exports', CARD_CODE)(
    (name) => {
      if (name === 'react') return reactStub;
      if (name === '../utils/containmentLifecycle') return LIFECYCLE_MOD;
      if (name === '../utils/datetime') return { formatNsCompact: (ns) => (ns ? `ns:${ns}` : '—') };
      if (name === '../i18n') return { useI18n: () => ({ t: (key) => `en:${key}` }), useLocaleTag: () => 'en-US' };
      throw new Error(`unexpected require from ContainmentLifecycleCard.tsx: ${name}`);
    },
    module, module.exports,
  );
  return { Component: module.exports.ContainmentLifecycleCard, driver };
}

async function resolveLoad(ctx, idx, plan, health = READY_HEALTH) {
  ctx.calls.fetchContainmentPlan[idx].resolve({ data: plan });
  ctx.calls.fetchEnforcementHealth[idx].resolve(health);
  await settle();
}

async function resolveSubmit(ctx, idx, action) {
  ctx.calls.containSecurityCase[idx].resolve({ data: action });
  await settle();
}

function captureClock(t, initialNow = 1_700_000_000_000) {
  let now = initialNow;
  let nextId = 1;
  const scheduled = [];
  const cleared = [];
  const orig = { set: global.setTimeout, clear: global.clearTimeout, win: global.window, now: Date.now };

  const fakeSetTimeout = (fn, ms) => {
    const id = nextId++;
    const entry = { id, ms, cleared: false, fired: false, fn() { entry.fired = true; fn(); } };
    scheduled.push(entry);
    return id;
  };
  const fakeClearTimeout = (id) => {
    cleared.push(id);
    const entry = scheduled.find((item) => item.id === id);
    if (entry) entry.cleared = true;
  };

  Object.assign(global, {
    setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout,
    window: { setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout },
  });
  Date.now = () => now;
  t.after(() => {
    Object.assign(global, { setTimeout: orig.set, clearTimeout: orig.clear, window: orig.win });
    Date.now = orig.now;
  });

  return {
    scheduled, cleared,
    get now() { return now; },
    advance(ms) { now += ms; },
    activeTimers: () => scheduled.filter((entry) => !entry.cleared && !entry.fired),
  };
}

function fieldValue(tree, dtLabel) {
  const container = find(tree, (n) => n.type === 'div' && n.children.some((c) => c?.type === 'dt' && textOf(c) === dtLabel));
  assert.ok(container, `expected field container for ${dtLabel}`);
  const dd = container.children.find((c) => c?.type === 'dd');
  assert.ok(dd, `expected <dd> for ${dtLabel}`);
  return textOf(dd);
}
const remainingOf = (tree) => fieldValue(tree, 'en:cont.lifecycle.field.remaining');

test('ContainmentDialog: locale switch preserves plan, selected PID, duration mode, and re-localizes errors', async () => {
  const ctx = loadContainmentDialog();
  const props = { caseId: 'case-1', open: true, onClose() {}, onContained() {} };
  const render = () => ctx.driver.render(ctx.Component, props);

  render();
  assert.equal(ctx.calls.fetchContainmentPlan.length, 1);
  assert.equal(ctx.calls.fetchEnforcementHealth.length, 1);
  await resolveLoad(ctx, 0, makePlan({
    original_target_valid: false,
    candidates: [
      { agent_id: 'agent-1', root_pid: 101, process_start_time: 10, display_name: 'worker-a' },
      { agent_id: 'agent-1', root_pid: 202, process_start_time: 20, display_name: 'worker-b' },
    ],
  }));

  let tree = render();
  const select = selectOf(tree);
  assert.equal(select.props.value, '', 'ambiguous alternate candidates start unselected');
  select.props.onChange({ target: { value: '202' } });
  radiosOf(tree)[1].props.onChange();

  // Switch locale: t receives a brand-new function reference.
  ctx.setLocale('zh');
  tree = render();
  assert.equal(ctx.calls.fetchContainmentPlan.length, 1, 'locale change must not refetch containment plan');
  assert.equal(ctx.calls.fetchEnforcementHealth.length, 1, 'locale change must not refetch enforcement health');
  assert.equal(selectOf(tree).props.value, 202, 'selected alternate PID must survive locale switch');
  assert.equal(radiosOf(tree)[1].props.checked, true, 'persistent duration choice must survive locale switch');
  const submitBtn = findButton(tree, 'zh:cont.footer.submit');
  assert.equal(submitBtn.props.disabled, false);

  // Trigger a submit error, then switch locale again to verify live re-localization.
  submitBtn.props.onClick();
  assert.deepEqual(ctx.calls.containSecurityCase[0].args, ['case-1', { root_pid: 202, duration_secs: null }], 'submitted request must use the preserved alternate PID and persistent mode');
  ctx.calls.containSecurityCase[0].reject(new SecurityApiClientError(409, { code: 'root_process_stale', message: 'stale', retryable: false }));
  await settle();
  assert.equal(alertText(render()), 'zh:cont.error.rootProcessStale');

  ctx.setLocale('en');
  tree = render();
  assert.equal(alertText(tree), 'en:cont.error.rootProcessStale', 'error banner must stay visible and re-localize on locale change');
  assert.equal(selectOf(tree).props.value, 202);
  assert.equal(radiosOf(tree)[1].props.checked, true);
});

test('ContainmentDialog: locale switch during in-flight submit keeps lock and invokes latest onContained', async () => {
  const ctx = loadContainmentDialog();
  const staleContained = [];
  const latestContained = [];
  let closeCalls = 0;
  let props = { caseId: 'case-1', open: true, onClose() { closeCalls += 1; }, onContained(a) { staleContained.push(a); } };
  const render = () => ctx.driver.render(ctx.Component, props);

  render();
  await resolveLoad(ctx, 0, makePlan());
  findButton(render(), 'en:cont.footer.submit').props.onClick();

  // Locale and parent callback change while containSecurityCase is still pending.
  ctx.setLocale('zh');
  props = { ...props, onContained(a) { latestContained.push(a); } };
  const tree = render();
  assert.equal(ctx.calls.fetchContainmentPlan.length, 1, 'locale change during submit must not reload');
  assert.equal(findButton(tree, 'zh:cont.footer.submit.loading').props.disabled, true);
  assert.equal(findButton(tree, 'zh:cont.footer.cancel').props.disabled, true);
  find(tree, (n) => n.props.role === 'dialog').props.onKeyDown({ key: 'Escape' });
  assert.equal(closeCalls, 0);

  const action = makeAction({ action_id: 'act-fresh' });
  await resolveSubmit(ctx, 0, action);
  assert.deepEqual(staleContained, [], 'must invoke the latest onContained callback');
  assert.deepEqual(latestContained, [action], 'in-flight submit must not be dropped on locale switch');
});

test('ContainmentDialog: synchronous double-submit and immediate close attempts are blocked before re-render', async () => {
  const ctx = loadContainmentDialog();
  let closeCalls = 0;
  const contained = [];
  const props = { caseId: 'case-1', open: true, onClose() { closeCalls += 1; }, onContained(a) { contained.push(a); } };
  const render = () => ctx.driver.render(ctx.Component, props);

  render();
  await resolveLoad(ctx, 0, makePlan({
    original_target_valid: false,
    candidates: [{ agent_id: 'agent-1', root_pid: 77, process_start_time: 5, display_name: 'solo-worker' }],
  }));

  const tree = render();
  const submitBtn = findButton(tree, 'en:cont.footer.submit');
  const backdrop = find(tree, (n) => n.props['data-testid'] === 'containment-backdrop');
  const dialog = find(tree, (n) => n.props.role === 'dialog');
  const headerClose = find(tree, (n) => n.type === 'button' && n.props['aria-label'] === 'en:cont.dialog.closeAria');
  const footerCancel = findButton(tree, 'en:cont.footer.cancel');

  // Fire duplicate submit and all four close paths synchronously before React re-renders.
  submitBtn.props.onClick();
  submitBtn.props.onClick();
  dialog.props.onKeyDown({ key: 'Escape' });
  backdrop.props.onClick({ target: backdrop, currentTarget: backdrop });
  headerClose.props.onClick();
  footerCancel.props.onClick();
  assert.equal(ctx.calls.containSecurityCase.length, 1, 'duplicate submit must be blocked synchronously');
  assert.equal(closeCalls, 0, 'close handlers must be blocked synchronously while submitting');

  const submittingTree = render();
  assert.equal(selectOf(submittingTree).props.disabled, true, 'target select must be disabled while submitting');
  for (const radio of radiosOf(submittingTree)) assert.equal(radio.props.disabled, true, 'duration radios must be disabled while submitting');

  await resolveSubmit(ctx, 0, makeAction({ action_id: 'act-once' }));
  assert.equal(contained.length, 1);
  findButton(render(), 'en:cont.footer.cancel').props.onClick();
  assert.equal(closeCalls, 1, 'close must unlock once submission settles');
});

test('ContainmentDialog: close/reopen, case switch, StrictMode remount, and unmount isolate stale async work', async () => {
  const ctx = loadContainmentDialog();
  const contained = [];
  let props = { caseId: 'case-1', open: true, onClose() {}, onContained(a) { contained.push(a); } };

  // StrictMode double-effect on mount must ignore the retired first fetch.
  ctx.driver.renderStrictMount(ctx.Component, props);
  assert.equal(ctx.calls.fetchContainmentPlan.length, 2);
  await resolveLoad(ctx, 0, makePlan({ source_path: '/secret/stale' }));
  assert.equal(textOf(ctx.driver.render(ctx.Component, props)).includes('/secret/stale'), false);

  await resolveLoad(ctx, 1, makePlan({ source_path: '/secret/case-1' }));
  let tree = ctx.driver.render(ctx.Component, props);
  assert.ok(textOf(tree).includes('/secret/case-1'));

  // Start submit, then close and reopen before it resolves.
  findButton(tree, 'en:cont.footer.submit').props.onClick();
  assert.equal(ctx.calls.containSecurityCase.length, 1);
  props = { ...props, open: false };
  assert.equal(ctx.driver.render(ctx.Component, props), null);

  props = { ...props, open: true };
  ctx.driver.render(ctx.Component, props);
  await resolveLoad(ctx, 2, makePlan({ source_path: '/secret/reopened' }));

  // Late resolution of the pre-close submit must be dropped without locking the reopened dialog.
  await resolveSubmit(ctx, 0, makeAction({ action_id: 'act-stale' }));
  assert.deepEqual(contained, []);

  findButton(ctx.driver.render(ctx.Component, props), 'en:cont.footer.submit').props.onClick();
  assert.equal(ctx.calls.containSecurityCase.length, 2, 'reopened dialog must clear previous submit lock');
  await resolveSubmit(ctx, 1, makeAction({ action_id: 'act-reopened' }));
  assert.deepEqual(contained.map((a) => a.action_id), ['act-reopened']);

  // Switching caseId while open must immediately hide the prior case's plan on the first render frame.
  props = { ...props, caseId: 'case-2' };
  const firstSwitchFrame = ctx.driver.render(ctx.Component, props);
  assert.equal(textOf(firstSwitchFrame).includes('/secret/reopened'), false);
  assert.equal(findButton(firstSwitchFrame, 'en:cont.footer.submit').props.disabled, true);

  await resolveLoad(ctx, 3, makePlan({ case_id: 'case-2', source_path: '/secret/case-2' }));
  tree = ctx.driver.render(ctx.Component, props);
  assert.ok(textOf(tree).includes('/secret/case-2'));

  // Unmounting during an in-flight submit must drop its late settlement cleanly.
  findButton(tree, 'en:cont.footer.submit').props.onClick();
  ctx.driver.unmount();
  await resolveSubmit(ctx, 2, makeAction({ action_id: 'act-unmounted' }));
  assert.deepEqual(contained.map((a) => a.action_id), ['act-reopened']);
});

test('ContainmentDialog: EnforcementApiError and prototype error codes map safely', async () => {
  const ctx = loadContainmentDialog();
  let props = { caseId: 'case-1', open: true, onClose() {}, onContained() {} };

  ctx.driver.render(ctx.Component, props);
  ctx.calls.fetchContainmentPlan[0].resolve({ data: makePlan() });
  ctx.calls.fetchEnforcementHealth[0].reject(new EnforcementApiError(503, 'enforcer_unavailable', 'enforcer offline', true));
  await settle();
  assert.equal(alertText(ctx.driver.render(ctx.Component, props)), 'en:cont.error.enforcerUnavailable', 'EnforcementApiError from fetchEnforcementHealth must map known codes');

  props = { ...props, caseId: 'case-2' };
  ctx.driver.render(ctx.Component, props);
  ctx.calls.fetchContainmentPlan[1].reject(new SecurityApiClientError(500, { code: 'toString', message: 'unexpected', retryable: false }));
  ctx.calls.fetchEnforcementHealth[1].resolve(READY_HEALTH);
  await settle();
  assert.equal(alertText(ctx.driver.render(ctx.Component, props)), 'en:cont.error.nonRetryable', 'inherited Object.prototype keys must not match containmentErrorMessages');
});

test('ContainmentLifecycleCard: terminal failed/expired actions do not run countdown timers or show stale prompts', (t) => {
  const clock = captureClock(t, 1_700_000_000_000);
  const cases = [
    ['failed temporary action with future expires_at_ns', makeAction({ lifecycle_state: 'failed', failure_stage: 'attach', expires_at_ns: (clock.now + 60_000) * 1_000_000 })],
    ['expired temporary action with past expires_at_ns', makeAction({ lifecycle_state: 'expired', expires_at_ns: (clock.now - 10_000) * 1_000_000 })],
    ['failed persistent action with null expires_at_ns', makeAction({ lifecycle_state: 'failed', failure_stage: 'attach', duration_secs: null, expires_at_ns: null })],
  ];
  for (const [label, action] of cases) {
    const { Component, driver } = loadContainmentLifecycleCard();
    const beforeCount = clock.scheduled.length;
    const tree = driver.render(Component, { ...CARD_PROPS, action });
    assert.equal(clock.scheduled.length, beforeCount, `${label} must not schedule any countdown timer`);
    assert.equal(remainingOf(tree), '—', `${label} must render a dash for remaining time`);
    driver.unmount();
  }
});

test('ContainmentLifecycleCard: cancels active timer on terminal transition with same expires_at_ns and clamps sub-ms delay', (t) => {
  const clock = captureClock(t, 1_000_000);
  const { Component, driver } = loadContainmentLifecycleCard();
  const expiresAtNs = (clock.now + 10_000) * 1_000_000;
  const active = makeAction({ lifecycle_state: 'active', expires_at_ns: expiresAtNs });

  // Transition from active -> failed keeping the exact same expires_at_ns.
  driver.render(Component, { ...CARD_PROPS, action: active });
  assert.equal(clock.activeTimers().length, 1);
  assert.equal(clock.scheduled[0].ms, 1_000);
  assert.equal(remainingOf(driver.render(Component, { ...CARD_PROPS, action: active })), '00:00:10');

  clock.advance(1_000);
  clock.scheduled[0].fn();
  assert.equal(remainingOf(driver.render(Component, { ...CARD_PROPS, action: active })), '00:00:09');
  const activeTimer = clock.scheduled[1];

  const failedTree = driver.render(Component, { ...CARD_PROPS, action: makeAction({ lifecycle_state: 'failed', failure_stage: 'detach', expires_at_ns: expiresAtNs }) });
  assert.equal(clock.activeTimers().length, 0, 'transitioning to failed must cancel the active timer');
  assert.ok(clock.cleared.includes(activeTimer.id));
  assert.equal(remainingOf(failedTree), '—');

  // A stale timer callback fired after cleanup must not re-arm a new timeout.
  const scheduledBeforeStale = clock.scheduled.length;
  activeTimer.fn();
  assert.equal(clock.scheduled.length, scheduledBeforeStale);
  driver.unmount();

  // Sub-millisecond remaining expiry (0.5 ms) must schedule >= 1 ms delay and stop once elapsed.
  const subMsCard = loadContainmentLifecycleCard();
  const halfMsAction = makeAction({ lifecycle_state: 'active', expires_at_ns: clock.now * 1_000_000 + 500_000 });
  subMsCard.driver.render(subMsCard.Component, { ...CARD_PROPS, action: halfMsAction });
  const subMsTimer = clock.scheduled.at(-1);
  assert.equal(subMsTimer.ms, 1, 'sub-millisecond remainder must clamp to 1 ms instead of spinning');

  clock.advance(1);
  subMsTimer.fn();
  assert.equal(remainingOf(subMsCard.driver.render(subMsCard.Component, { ...CARD_PROPS, action: halfMsAction })), 'en:cont.remaining.waitRefresh');
  assert.equal(clock.activeTimers().length, 0, 'timer must stop once expiry has passed');
  subMsCard.driver.unmount();
});

test('ContainmentLifecycleCard: disables upgrade button while reviewing and guards unknown failure_stage', (t) => {
  captureClock(t, 1_700_000_000_000);
  const { Component, driver } = loadContainmentLifecycleCard();

  const reviewingTree = driver.render(Component, { ...CARD_PROPS, action: null, reviewing: true });
  assert.equal(findButton(reviewingTree, 'en:cont.lifecycle.upgrade').props.disabled, true, 'upgrade button must be disabled while a case review is in flight');

  const stageTree = driver.render(Component, { ...CARD_PROPS, action: makeAction({ lifecycle_state: 'failed', failure_stage: 'toString' }) });
  assert.equal(fieldValue(stageTree, 'en:cont.lifecycle.field.failureStage'), '—', 'unknown or inherited failure_stage keys must render a dash safely');
  driver.unmount();
});
