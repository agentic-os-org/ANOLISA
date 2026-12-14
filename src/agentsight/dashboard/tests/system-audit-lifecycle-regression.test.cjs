const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');
const babel = require('@babel/core');

// Behavioral lifecycle regression tests for SystemAuditPage:
// 1. Mounted URL searchParams sync (agent_id & case_id)
// 2. Post-commit review() refreshes list and invalidates pre-commit reads even after case switch
// 3. Stale filter closure across await + openCase() preserving load() error banners
// 4. loadMoreEvents synchronous lock, refresh reset, stale-finally guard, and honest Pagination range
// 5. Unmount cleanup (zero post-unmount state writes or follow-up fetches) and StrictMode remount

const REAL_SET_TIMEOUT = setTimeout;
const settle = async () => {
  await new Promise((resolve) => REAL_SET_TIMEOUT(resolve, 0));
  await new Promise((resolve) => REAL_SET_TIMEOUT(resolve, 0));
};

const transpile = (relativePath) => babel.transformFileSync(join(process.cwd(), relativePath), {
  presets: [
    ['@babel/preset-env', { targets: { node: 'current' } }],
    ['@babel/preset-typescript', { isTSX: true, allExtensions: true }],
    ['@babel/preset-react', { runtime: 'classic' }],
  ],
}).code;

const AUDIT_PAGE_CODE = transpile('src/pages/SystemAuditPage.tsx');
const PAGINATION_NEW_CODE = transpile('src/components/Pagination.tsx');

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const makeSpy = (bucket) => (...args) => {
  const d = deferred();
  bucket.push({ args, ...d });
  return d.promise;
};

const depsChanged = (prev, next) => !prev || !next || prev.length !== next.length
  || prev.some((val, i) => !Object.is(val, next[i]));

const FRAGMENT = Symbol.for('react.fragment');
const createElement = (type, props, ...children) => ({
  type,
  props: props || {},
  children: children.flat(Infinity),
});

function createReactDriver() {
  const slots = [];
  let cursor = 0;
  let pendingEffects = [];
  let stateWriteCount = 0;
  let unmounted = false;
  let postUnmountWrites = 0;

  const hooks = {
    useState(initial) {
      const idx = cursor++;
      if (!(idx in slots)) {
        const slot = {
          value: typeof initial === 'function' ? initial() : initial,
          setter(next) {
            stateWriteCount += 1;
            if (unmounted) postUnmountWrites += 1;
            slot.value = typeof next === 'function' ? next(slot.value) : next;
          },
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
    useCallback(fn, deps) {
      return hooks.useMemo(() => fn, deps);
    },
  };

  function runRender(Component, props = {}, strict = false) {
    cursor = 0;
    pendingEffects = [];
    const element = Component(props);
    const batch = pendingEffects.slice();
    pendingEffects = [];
    for (const e of batch) {
      if (typeof e.prevCleanup === 'function') e.prevCleanup();
    }
    for (const e of batch) {
      slots[e.idx] = { deps: e.deps, cleanup: e.fn() };
    }
    if (strict) {
      for (const e of batch) {
        if (typeof slots[e.idx]?.cleanup === 'function') slots[e.idx].cleanup();
      }
      for (const e of batch) {
        slots[e.idx] = { deps: e.deps, cleanup: e.fn() };
      }
    }
    return element;
  }

  return {
    hooks,
    render: (Component, props = {}) => runRender(Component, props, false),
    renderStrictMount: (Component, props = {}) => runRender(Component, props, true),
    unmount() {
      unmounted = true;
      for (const slot of slots) {
        if (slot && 'deps' in slot && typeof slot.cleanup === 'function') {
          const cleanup = slot.cleanup;
          slot.cleanup = undefined;
          cleanup();
        }
      }
    },
    get stateWriteCount() { return stateWriteCount; },
    get postUnmountWrites() { return postUnmountWrites; },
  };
}

function walk(node, out = []) {
  if (node == null || typeof node === 'boolean') return out;
  if (Array.isArray(node)) {
    node.forEach((child) => walk(child, out));
    return out;
  }
  if (typeof node !== 'object') return out;
  out.push(node);
  if (Array.isArray(node.children)) walk(node.children, out);
  return out;
}

const textOf = (node) => walk(node)
  .flatMap((item) => (Array.isArray(item.children) ? item.children : []))
  .filter((child) => typeof child === 'string' || typeof child === 'number')
  .map(String)
  .join('');

const findAll = (tree, predicate) => walk(tree).filter(predicate);
const findOne = (tree, predicate) => walk(tree).find(predicate);

function expandComposite(node) {
  if (node == null || typeof node !== 'object') return node;
  if (Array.isArray(node)) return node.map(expandComposite);
  if (typeof node.type === 'function') {
    const rendered = node.type(node.props || {});
    return expandComposite(rendered);
  }
  return {
    ...node,
    children: Array.isArray(node.children) ? node.children.map(expandComposite) : [],
  };
}

function mountAuditPage({ initialQuery = '' } = {}) {
  const driver = createReactDriver();
  let currentParams = new URLSearchParams(initialQuery);
  const setSearchParamsCalls = [];
  const calls = {
    fetchAuditSummary: [],
    fetchSecurityCases: [],
    fetchAuditSessions: [],
    fetchAuditEvents: [],
    fetchEnforcementBindings: [],
    fetchSecurityCase: [],
    reviewSecurityCase: [],
  };

  const reactApi = { Fragment: FRAGMENT, createElement, ...driver.hooks };
  const reactStub = { __esModule: true, ...reactApi, default: reactApi };

  const paginationMod = { exports: {} };
  new Function('require', 'module', 'exports', PAGINATION_NEW_CODE)(
    (id) => (id === 'react' ? reactStub : {}),
    paginationMod,
    paginationMod.exports,
  );

  const componentStub = (name) => Object.assign(
    (props) => createElement(name, props),
    { displayName: name },
  );

  const t = (key, args) => (args ? `${key}:${JSON.stringify(args)}` : key);
  const mod = { exports: {} };
  const stubs = {
    react: reactStub,
    'react-router-dom': {
      useNavigate: () => () => {},
      useSearchParams: () => [
        currentParams,
        (next) => {
          currentParams = next instanceof URLSearchParams ? new URLSearchParams(next) : new URLSearchParams(next);
          setSearchParamsCalls.push(currentParams.toString());
        },
      ],
    },
    '../i18n': {
      useI18n: () => ({ t, locale: 'en' }),
      useLocaleTag: () => 'en-US',
    },
    '../components/ContainmentDialog': { ContainmentDialog: componentStub('ContainmentDialog') },
    '../components/ContainmentLifecycleCard': { ContainmentLifecycleCard: componentStub('ContainmentLifecycleCard') },
    '../components/Pagination': paginationMod.exports,
    '../utils/enforcementMode': { effectiveBindingMode: () => 'audit' },
    '../utils/ruleReason': { translateRuleReason: (text) => text },
    '../utils/apiClient': Object.fromEntries(
      Object.entries(calls).map(([name, bucket]) => [name, makeSpy(bucket)]),
    ),
  };

  new Function('require', 'module', 'exports', AUDIT_PAGE_CODE)(
    (id) => {
      if (id in stubs) return stubs[id];
      throw new Error(`unexpected require from SystemAuditPage.tsx: ${id}`);
    },
    mod,
    mod.exports,
  );

  const SystemAuditPage = mod.exports.SystemAuditPage;
  const render = () => driver.render(SystemAuditPage);
  const renderStrict = () => driver.renderStrictMount(SystemAuditPage);

  const makeCase = (id, overrides = {}) => ({
    case_id: id,
    agent_id: 'agent-a',
    session_id: `sess-${id}`,
    summary: `Summary ${id}`,
    severity: 'high',
    status: 'open',
    blocked: false,
    risk_score: 80,
    updated_at_ns: 1_000_000_000,
    policy_id: 'pol-1',
    policy_revision: 1,
    evidence: [],
    ...overrides,
  });

  const makeEvents = (start, count) => Array.from({ length: count }, (_, i) => ({
    event_id: `evt-${start + i}`,
    session_id: `sess-${start + i}`,
    event_type: 'file_action',
    pid: 1000 + start + i,
    result: 'allowed',
  }));

  const answerLoadAt = async (index, {
    summary = { total: 10, affected_sessions: 2, risk_cases_total: 2, risk_cases_open: 2, risk_cases_blocked: 0 },
    summaryError = null,
    cases = [makeCase('case-a'), makeCase('case-b')],
    caseTotal = cases.length,
    sessions = [],
    sessionTotal = sessions.length,
    events = makeEvents(0, 50),
    eventTotal = events.length,
    eventNextOffset = null,
    bindings = [],
  } = {}) => {
    const s = calls.fetchAuditSummary[index];
    if (summaryError) s.reject(summaryError);
    else s.resolve({ data: summary });
    calls.fetchSecurityCases[index].resolve({ data: { items: cases, total: caseTotal } });
    calls.fetchAuditSessions[index].resolve({ data: { items: sessions, total: sessionTotal } });
    calls.fetchAuditEvents[index].resolve({ data: { items: events, total: eventTotal, next_offset: eventNextOffset } });
    calls.fetchEnforcementBindings[index].resolve({ bindings });
    await settle();
  };

  return {
    driver,
    calls,
    render,
    renderStrict,
    makeCase,
    makeEvents,
    answerLoadAt,
    setQuery(nextQuery) {
      currentParams = new URLSearchParams(nextQuery);
    },
    setSearchParamsCalls,
  };
}

test('system audit lifecycle: mounted URL agent_id change updates filter and resets caseOffset', async () => {
  const h = mountAuditPage({ initialQuery: 'agent_id=agent-a' });
  let tree = h.render();
  assert.equal(h.calls.fetchSecurityCases.length, 1);
  assert.equal(h.calls.fetchSecurityCases[0].args[0].agent_id, 'agent-a');
  assert.equal(h.calls.fetchSecurityCases[0].args[0].offset, 0);

  await h.answerLoadAt(0, {
    cases: Array.from({ length: 20 }, (_, i) => h.makeCase(`a-${i}`, { agent_id: 'agent-a' })),
    caseTotal: 40,
  });
  tree = h.render();

  // Move to page 2 (offset=20)
  const pager = findOne(tree, (el) => el.props?.limit === 20 && typeof el.props?.onPageChange === 'function');
  assert.ok(pager, 'case pager should render');
  pager.props.onPageChange(20);
  tree = h.render();
  assert.equal(h.calls.fetchSecurityCases.length, 2);
  assert.equal(h.calls.fetchSecurityCases[1].args[0].offset, 20);
  await h.answerLoadAt(1, { cases: [h.makeCase('a-20', { agent_id: 'agent-a' })], caseTotal: 40 });

  // Navigate URL to agent_id=agent-b while mounted
  h.setQuery('agent_id=agent-b');
  tree = h.render();
  // Effect updates caseAgentFilter and caseOffset -> re-render runs load effect
  tree = h.render();
  assert.equal(h.calls.fetchSecurityCases.length, 3, 'URL agent_id change must re-query cases');
  assert.equal(h.calls.fetchSecurityCases[2].args[0].agent_id, 'agent-b');
  assert.equal(h.calls.fetchSecurityCases[2].args[0].offset, 0, 'URL agent_id change must reset offset to 0');

  // Clear agent_id from URL while mounted
  await h.answerLoadAt(2, { cases: [h.makeCase('b-1', { agent_id: 'agent-b' })], caseTotal: 1 });
  h.setQuery('');
  h.render();
  h.render();
  assert.equal(h.calls.fetchSecurityCases.length, 4, 'clearing URL agent_id must re-query cases');
  assert.equal(h.calls.fetchSecurityCases[3].args[0].agent_id, undefined);
});

test('system audit lifecycle: mounted URL case_id change opens new case and drops stale detail', async () => {
  const h = mountAuditPage({ initialQuery: '' });
  h.render();
  await h.answerLoadAt(0);
  assert.equal(h.calls.fetchSecurityCase.length, 0);

  // Navigate to ?case_id=case-1 while mounted
  h.setQuery('case_id=case-1');
  h.render();
  assert.equal(h.calls.fetchSecurityCase.length, 1);
  assert.equal(h.calls.fetchSecurityCase[0].args[0], 'case-1');

  // Before case-1 resolves, navigate to ?case_id=case-2
  h.setQuery('case_id=case-2');
  h.render();
  assert.equal(h.calls.fetchSecurityCase.length, 2);
  assert.equal(h.calls.fetchSecurityCase[1].args[0], 'case-2');

  // Resolve case-2 first, then stale case-1 late
  h.calls.fetchSecurityCase[1].resolve({ data: h.makeCase('case-2', { summary: 'Case Two Detail' }) });
  await settle();
  h.calls.fetchSecurityCase[0].resolve({ data: h.makeCase('case-1', { summary: 'Stale Case One' }) });
  await settle();

  const tree = h.render();
  assert.ok(textOf(tree).includes('Case Two Detail'), 'new case_id detail must be shown');
  assert.ok(!textOf(tree).includes('Stale Case One'), 'stale case_id detail must be dropped');
});

test('system audit lifecycle: review() after commit still refreshes list and invalidates pre-commit read after case switch', async () => {
  const previousWindow = global.window;
  global.window = { confirm: () => true };
  try {
    const h = mountAuditPage();
    let tree = h.render();
    await h.answerLoadAt(0, {
      summary: { total: 10, affected_sessions: 2, risk_cases_total: 2, risk_cases_open: 2, risk_cases_blocked: 0 },
      cases: [h.makeCase('case-a', { status: 'open' }), h.makeCase('case-b', { status: 'open' })],
    });
    tree = h.render();

    // Open case-a
    findOne(tree, (el) => el.type === 'button' && el.props?.key === 'case-a').props.onClick();
    h.calls.fetchSecurityCase[0].resolve({ data: h.makeCase('case-a', { status: 'open', summary: 'Case A Open' }) });
    await settle();
    tree = h.render();

    // Start a slow pre-commit refresh
    const refreshBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === 'common.refresh');
    refreshBtn.props.onClick();
    assert.equal(h.calls.fetchSecurityCases.length, 2, 'pre-commit load started');

    // Submit review('confirmed') on case-a
    const confirmBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === 'audit.button.confirmRisk');
    const reviewPromise = confirmBtn.props.onClick();
    assert.equal(h.calls.reviewSecurityCase.length, 1);

    // While review is in flight, user switches to case-b
    tree = h.render();
    findOne(tree, (el) => el.type === 'button' && el.props?.key === 'case-b').props.onClick();
    h.calls.fetchSecurityCase[1].resolve({ data: h.makeCase('case-b', { status: 'open', summary: 'Case B Active' }) });
    await settle();

    // Server commits review for case-a
    h.calls.reviewSecurityCase[0].resolve({});
    await settle();

    // Post-commit refresh MUST have been triggered (load #3), invalidating slow pre-commit load #2
    assert.equal(h.calls.fetchSecurityCases.length, 3, 'review commit must trigger post-commit list refresh');
    // Answer post-commit load #3 first with updated state
    await h.answerLoadAt(2, {
      summary: { total: 10, affected_sessions: 2, risk_cases_total: 2, risk_cases_open: 1, risk_cases_blocked: 0 },
      cases: [h.makeCase('case-a', { status: 'confirmed' }), h.makeCase('case-b', { status: 'open' })],
    });
    // Now answer slow pre-commit load #2 late with stale data
    await h.answerLoadAt(1, {
      summary: { total: 10, affected_sessions: 2, risk_cases_total: 2, risk_cases_open: 2, risk_cases_blocked: 0 },
      cases: [h.makeCase('case-a', { status: 'open' }), h.makeCase('case-b', { status: 'open' })],
    });
    await reviewPromise;

    tree = h.render();
    // Case B must remain selected (review did not re-open Case A)
    assert.equal(h.calls.fetchSecurityCase.length, 2, 'review must not re-open Case A after switching to Case B');
    assert.ok(textOf(tree).includes('Case B Active'));
    // Open count stat card must reflect post-commit count (1), not stale pre-commit count (2)
    const openCard = findOne(tree, (el) => el.props?.labelKey === 'audit.stats.open.label');
    assert.equal(openCard.props.value, 1, 'open case count must reflect post-commit refresh');
  } finally {
    global.window = previousWindow;
  }
});

test('system audit lifecycle: review() and handleContained() refetch using latest filters, not stale closure', async () => {
  const previousWindow = global.window;
  global.window = { confirm: () => true };
  try {
    const h = mountAuditPage();
    let tree = h.render();
    await h.answerLoadAt(0, { cases: [h.makeCase('case-a')] });
    tree = h.render();

    // Open case-a
    findOne(tree, (el) => el.type === 'button' && el.props?.key === 'case-a').props.onClick();
    h.calls.fetchSecurityCase[0].resolve({ data: h.makeCase('case-a') });
    await settle();
    tree = h.render();

    // Start review('confirmed') while filter is 'all'
    const confirmBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === 'audit.button.confirmRisk');
    const reviewPromise = confirmBtn.props.onClick();

    // While review is in flight, user changes status filter to 'confirmed' and blockedOnly to true
    const statusSelect = findOne(tree, (el) => el.type === 'select' && el.props?.value === 'all');
    statusSelect.props.onChange({ target: { value: 'confirmed' } });
    const blockedCheckbox = findOne(tree, (el) => el.type === 'input' && el.props?.type === 'checkbox');
    blockedCheckbox.props.onChange({ target: { checked: true } });
    tree = h.render();
    // Filter-change load (#1) triggered
    await h.answerLoadAt(1, { cases: [] });

    // Review finishes and calls load() (#2) — MUST use latest filters (status='confirmed', blocked=true)
    h.calls.reviewSecurityCase[0].resolve({});
    await settle();
    const postReviewQuery = h.calls.fetchSecurityCases.at(-1).args[0];
    assert.equal(postReviewQuery.status, 'confirmed', 'post-review load must use current status filter');
    assert.equal(postReviewQuery.blocked, true, 'post-review load must use current blocked filter');

    await h.answerLoadAt(h.calls.fetchSecurityCases.length - 1, { cases: [] });
    h.calls.fetchSecurityCase.at(-1).resolve({ data: h.makeCase('case-a', { status: 'confirmed' }) });
    await settle();
    await reviewPromise;

    // Also verify handleContained() honors latest filters and preserves load() error banner
    tree = h.render();
    const dialog = findOne(tree, (el) => el.type?.displayName === 'ContainmentDialog');
    assert.ok(dialog, 'ContainmentDialog should render for selected case');
    const clearBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '清除筛选');
    clearBtn.props.onClick();
    tree = h.render();
    await h.answerLoadAt(h.calls.fetchSecurityCases.length - 1, { cases: [h.makeCase('case-a')] });

    const containedPromise = dialog.props.onContained();
    await h.answerLoadAt(h.calls.fetchSecurityCases.length - 1, {
      summaryError: new Error('containment summary error'),
      cases: [h.makeCase('case-a')],
    });
    const postContainQuery = h.calls.fetchSecurityCases.at(-1).args[0];
    assert.equal(postContainQuery.status, undefined, 'handleContained load must use cleared status filter');
    assert.equal(postContainQuery.blocked, undefined, 'handleContained load must use cleared blocked filter');
    h.calls.fetchSecurityCase.at(-1).resolve({ data: h.makeCase('case-a') });
    await settle();
    await containedPromise;
    tree = h.render();
    assert.ok(
      textOf(tree).includes('containment summary error'),
      'handleContained must preserve load() error banner when openCase succeeds',
    );
  } finally {
    global.window = previousWindow;
  }
});

test('system audit lifecycle: refresh() preserves load() error banner instead of openCase() clearing it', async () => {
  const h = mountAuditPage();
  let tree = h.render();
  await h.answerLoadAt(0, { cases: [h.makeCase('case-a'), h.makeCase('case-b')] });
  tree = h.render();

  // Select case-a
  findOne(tree, (el) => el.type === 'button' && el.props?.key === 'case-a').props.onClick();
  h.calls.fetchSecurityCase[0].resolve({ data: h.makeCase('case-a') });
  await settle();
  tree = h.render();

  // Click refresh; summary endpoint fails while cases succeed
  const refreshBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === 'common.refresh');
  const refreshPromise = refreshBtn.props.onClick();
  await h.answerLoadAt(1, {
    summaryError: new Error('summary backend down'),
    cases: [h.makeCase('case-a'), h.makeCase('case-b')],
  });

  // Refresh proceeds to reload selected case-a detail cleanly
  assert.equal(h.calls.fetchSecurityCase.length, 2);
  h.calls.fetchSecurityCase[1].resolve({ data: h.makeCase('case-a') });
  await settle();
  await refreshPromise;

  tree = h.render();
  assert.ok(
    textOf(tree).includes('summary backend down'),
    'load() failure banner must remain visible after openCase() finishes during refresh',
  );

  // Direct user click on case-b clears the old banner
  findOne(tree, (el) => el.type === 'button' && el.props?.key === 'case-b').props.onClick();
  h.calls.fetchSecurityCase[2].resolve({ data: h.makeCase('case-b') });
  await settle();
  tree = h.render();
  assert.ok(
    !textOf(tree).includes('summary backend down'),
    'direct case click should clear prior error banner',
  );
});

test('system audit lifecycle: loadMoreEvents blocks same-frame double clicks, resets on refresh, guards stale finally, and updates Pagination range', async () => {
  const h = mountAuditPage();
  let tree = h.render();
  await h.answerLoadAt(0, {
    events: h.makeEvents(0, 50),
    eventTotal: 150,
    eventNextOffset: 50,
  });
  tree = h.render();

  // Switch to Events tab
  findOne(tree, (el) => el.type === 'button' && textOf(el) === 'audit.tab.events').props.onClick();
  tree = h.render();
  const initialExpanded = expandComposite(tree);
  assert.ok(textOf(initialExpanded).includes('1–50 / 150'), 'initial single-page range should be 1–50 / 150');
  assert.ok(textOf(initialExpanded).includes('1/3'), 'initial single-page indicator should be 1/3');

  // Same-frame double click on "加载更多" must issue only ONE fetchAuditEvents call
  const loadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  assert.ok(loadMoreBtn, 'load-more button should render');
  const callsBefore = h.calls.fetchAuditEvents.length;
  loadMoreBtn.props.onClick();
  loadMoreBtn.props.onClick();
  assert.equal(h.calls.fetchAuditEvents.length, callsBefore + 1, 'same-frame double click must not issue duplicate requests');

  // While first loadMore is still hanging, user clicks Refresh
  tree = h.render();
  const refreshBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === 'common.refresh');
  refreshBtn.props.onClick();
  // Immediately after load() starts, loadingMore must be reset (not stuck at '加载中...')
  tree = h.render();
  assert.ok(!textOf(tree).includes('加载中...'), 'refresh must clear stuck loadingMore state');

  // Answer refresh (#1)
  const refreshIdx = h.calls.fetchSecurityCases.length - 1;
  const refreshEventCall = h.calls.fetchAuditEvents.at(-1);
  h.calls.fetchAuditSummary[refreshIdx].resolve({ data: { total: 150 } });
  h.calls.fetchSecurityCases[refreshIdx].resolve({ data: { items: [], total: 0 } });
  h.calls.fetchAuditSessions[refreshIdx].resolve({ data: { items: [], total: 0 } });
  refreshEventCall.resolve({ data: { items: h.makeEvents(0, 50), total: 150, next_offset: 50 } });
  h.calls.fetchEnforcementBindings[refreshIdx].resolve({ bindings: [] });
  await settle();
  tree = h.render();

  // Start second loadMore on the fresh list
  const freshLoadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  freshLoadMoreBtn.props.onClick();
  const secondLoadMoreCall = h.calls.fetchAuditEvents.at(-1);
  tree = h.render();
  assert.ok(textOf(tree).includes('加载中...'), 'second loadMore should show loading state');

  // Now settle the hanging OLD loadMore (#1); its finally MUST NOT clear loadingMore for request #2
  h.calls.fetchAuditEvents[callsBefore].resolve({
    data: { items: h.makeEvents(900, 50), total: 150, next_offset: 100 },
  });
  await settle();
  tree = h.render();
  assert.ok(textOf(tree).includes('加载中...'), 'stale loadMore finally must not unlock active loadMore');
  assert.ok(!textOf(tree).includes('sess-900'), 'stale loadMore rows must not append to fresh list');

  // Resolve second loadMore with rows 50..99 -> total loaded is now 100
  secondLoadMoreCall.resolve({
    data: { items: h.makeEvents(50, 50), total: 150, next_offset: 100 },
  });
  await settle();
  tree = h.render();
  const expanded = expandComposite(tree);
  assert.ok(textOf(expanded).includes('1–100 / 150'), 'Pagination must reflect 100 loaded events instead of 1–50 / 150');
  assert.ok(textOf(expanded).includes('1–2/3'), 'Pagination page indicator must show multi-page span 1–2/3 when 100 rows are loaded');

  // Clicking Next on Pagination must jump to offset 100 (skipping already-loaded 50..99)
  const nextBtn = findOne(expanded, (el) => el.type === 'button' && textOf(el) === 'common.next');
  assert.ok(nextBtn && !nextBtn.props.disabled, 'Next button should be enabled when 100 < 150');
  // Load final 50 rows via loadMore -> all 150 events are displayed and Next must become disabled
  const thirdLoadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  thirdLoadMoreBtn.props.onClick();
  h.calls.fetchAuditEvents.at(-1).resolve({
    data: { items: h.makeEvents(100, 50), total: 150, next_offset: null },
  });
  await settle();
  const fullExpanded = expandComposite(h.render());
  assert.ok(textOf(fullExpanded).includes('1–150 / 150'), 'Pagination must reflect all 150 loaded events');
  assert.ok(textOf(fullExpanded).includes('1–3/3'), 'Pagination page indicator must show 1–3/3 when all 150 rows are loaded');
  const fullNextBtn = findOne(fullExpanded, (el) => el.type === 'button' && textOf(el) === 'common.next');
  assert.equal(fullNextBtn.props.disabled, true, 'Next button must be disabled once all 150 events are loaded');

  // Verify jumping from the 100-row state advances directly to offset 100 -> 3/3, and Prev steps back to 50
  nextBtn.props.onClick();
  tree = h.render();
  assert.equal(h.calls.fetchAuditEvents.at(-1).args[0].offset, 100, 'Next page must advance past all loaded rows to offset 100');
  const page3Idx = h.calls.fetchSecurityCases.length - 1;
  h.calls.fetchAuditSummary[page3Idx].resolve({ data: { total: 150 } });
  h.calls.fetchSecurityCases[page3Idx].resolve({ data: { items: [], total: 0 } });
  h.calls.fetchAuditSessions[page3Idx].resolve({ data: { items: [], total: 0 } });
  h.calls.fetchAuditEvents.at(-1).resolve({ data: { items: h.makeEvents(100, 50), total: 150, next_offset: null } });
  h.calls.fetchEnforcementBindings[page3Idx].resolve({ bindings: [] });
  await settle();
  const page3Expanded = expandComposite(h.render());
  assert.ok(textOf(page3Expanded).includes('101–150 / 150'), 'Page 3 should display 101–150 / 150');
  assert.ok(textOf(page3Expanded).includes('3/3'), 'Page 3 indicator should display 3/3');
  const prevBtn = findOne(page3Expanded, (el) => el.type === 'button' && textOf(el) === 'common.prev');
  assert.ok(prevBtn && !prevBtn.props.disabled, 'Prev button should be enabled on page 3');
  prevBtn.props.onClick();
  tree = h.render();
  assert.equal(h.calls.fetchAuditEvents.at(-1).args[0].offset, 50, 'Prev page from offset 100 must step back by one pageSize to offset 50');

  // Short-page server response (30 rows while total=150) must report actual events.length, not 1–50
  const shortPage = mountAuditPage();
  let shortTree = shortPage.render();
  const makeSessions = (count) => Array.from({ length: count }, (_, idx) => ({
    session_id: `short-sess-${idx}`,
    security_event_count: 1,
    first_seen_ns: 1_000_000_000,
    last_seen_ns: 2_000_000_000,
  }));
  await shortPage.answerLoadAt(0, {
    sessions: makeSessions(12),
    sessionTotal: 60,
    events: shortPage.makeEvents(0, 30),
    eventTotal: 150,
    eventNextOffset: 30,
  });
  shortTree = shortPage.render();
  findOne(shortTree, (el) => el.type === 'button' && textOf(el) === 'audit.tab.sessions').props.onClick();
  const shortSessionsExpanded = expandComposite(shortPage.render());
  assert.ok(textOf(shortSessionsExpanded).includes('1–12 / 60'), 'short sessions page must display actual loaded rows 1–12 / 60');
  assert.ok(!textOf(shortSessionsExpanded).includes('1–20 / 60'), 'short sessions page must not over-report 1–20 / 60');
  findOne(shortSessionsExpanded, (el) => el.type === 'button' && textOf(el) === 'common.next').props.onClick();
  shortPage.render();
  assert.equal(shortPage.calls.fetchAuditSessions.at(-1).args[0].offset, 12, 'Next after a 12-row short sessions page must advance to offset 12');

  // Switch to Events tab on a fresh short-page mount and verify 1–30 / 150 + empty failed slice disables Next
  const shortEvents = mountAuditPage();
  let shortEventsTree = shortEvents.render();
  await shortEvents.answerLoadAt(0, {
    events: shortEvents.makeEvents(0, 30),
    eventTotal: 150,
    eventNextOffset: 30,
  });
  shortEventsTree = shortEvents.render();
  findOne(shortEventsTree, (el) => el.type === 'button' && textOf(el) === 'audit.tab.events').props.onClick();
  const shortExpanded = expandComposite(shortEvents.render());
  assert.ok(textOf(shortExpanded).includes('1–30 / 150'), 'short page must display actual loaded rows 1–30 / 150');
  assert.ok(!textOf(shortExpanded).includes('1–50 / 150'), 'short page must not over-report 1–50 / 150');
  const shortNextBtn = findOne(shortExpanded, (el) => el.type === 'button' && textOf(el) === 'common.next');
  shortNextBtn.props.onClick();
  shortEvents.render();
  assert.equal(shortEvents.calls.fetchAuditEvents.at(-1).args[0].offset, 30, 'Next after a 30-row short page must advance to offset 30');

  // If the events fetch fails while prior eventTotal=150 stays set, Pagination shows 0 / 150 and disables Next
  const failedIdx = shortEvents.calls.fetchSecurityCases.length - 1;
  shortEvents.calls.fetchAuditSummary[failedIdx].resolve({ data: { total: 150 } });
  shortEvents.calls.fetchSecurityCases[failedIdx].resolve({ data: { items: [], total: 0 } });
  shortEvents.calls.fetchAuditSessions[failedIdx].resolve({ data: { items: [], total: 0 } });
  shortEvents.calls.fetchAuditEvents.at(-1).reject(new Error('events backend down'));
  shortEvents.calls.fetchEnforcementBindings[failedIdx].resolve({ bindings: [] });
  await settle();
  const failedExpanded = expandComposite(shortEvents.render());
  assert.ok(textOf(failedExpanded).includes('0 / 150'), 'failed events slice must display 0 / 150');
  const failedNextBtn = findOne(failedExpanded, (el) => el.type === 'button' && textOf(el) === 'common.next');
  assert.equal(failedNextBtn.props.disabled, true, 'Next button must be disabled when visibleCount is 0');
});

test('system audit lifecycle: unmount drops in-flight resolutions without state writes and StrictMode remount works', async () => {
  const previousWindow = global.window;
  global.window = { confirm: () => true };
  try {
    // StrictMode mount -> cleanup -> remount must leave component live
    const strict = mountAuditPage();
    strict.renderStrict();
    await strict.answerLoadAt(strict.calls.fetchSecurityCases.length - 1, {
      cases: [strict.makeCase('case-strict', { summary: 'Strict Live Case' })],
    });
    const strictTree = strict.render();
    assert.ok(textOf(strictTree).includes('Strict Live Case'), 'StrictMode remount must allow load() writes');

    // Unmount with in-flight load(), openCase(), review(), and loadMoreEvents()
    const h = mountAuditPage();
    let tree = h.render();
    await h.answerLoadAt(0, {
      cases: [h.makeCase('case-a')],
      events: h.makeEvents(0, 50),
      eventTotal: 150,
      eventNextOffset: 50,
    });
    tree = h.render();

    // Open case-a and resolve it so review button exists
    findOne(tree, (el) => el.type === 'button' && el.props?.key === 'case-a').props.onClick();
    h.calls.fetchSecurityCase[0].resolve({ data: h.makeCase('case-a') });
    await settle();
    tree = h.render();

    // Kick off in-flight review() + openCase() + refresh()
    findOne(tree, (el) => el.type === 'button' && textOf(el) === 'audit.button.confirmRisk').props.onClick();
    findOne(tree, (el) => el.type === 'button' && textOf(el) === 'common.refresh').props.onClick();

    // Unmount before any of them settle
    const caseCallsBeforeUnmount = h.calls.fetchSecurityCase.length;
    const listCallsBeforeUnmount = h.calls.fetchSecurityCases.length;
    h.driver.unmount();

    // Settle all pending requests after unmount
    h.calls.reviewSecurityCase[0].resolve({});
    await h.answerLoadAt(1, { cases: [h.makeCase('case-a', { status: 'confirmed' })] });
    await settle();

    assert.equal(h.driver.postUnmountWrites, 0, 'unmounted component must not perform setState');
    assert.equal(h.calls.fetchSecurityCase.length, caseCallsBeforeUnmount, 'unmounted component must not trigger openCase');
    assert.equal(h.calls.fetchSecurityCases.length, listCallsBeforeUnmount, 'unmounted component must not trigger follow-up load');
  } finally {
    global.window = previousWindow;
  }
});

test('system audit lifecycle: loadMoreEvents is disabled and blocked while load() is in flight', async () => {
  const h = mountAuditPage();
  let tree = h.render();
  await h.answerLoadAt(0, {
    events: h.makeEvents(0, 50),
    eventTotal: 150,
    eventNextOffset: 50,
  });
  tree = h.render();

  findOne(tree, (el) => el.type === 'button' && textOf(el) === 'audit.tab.events').props.onClick();
  tree = h.render();
  const initialLoadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  assert.equal(initialLoadMoreBtn.props.disabled, false, 'load-more button should be enabled when idle');

  // Same-frame race: clicking Refresh starts load() before React re-renders loading=true;
  // invoking loadMoreEvents synchronously in the same frame must still be blocked by loadInFlightRef.
  const eventsCallsBeforeRefresh = h.calls.fetchAuditEvents.length;
  findOne(tree, (el) => el.type === 'button' && textOf(el) === 'common.refresh').props.onClick();
  initialLoadMoreBtn.props.onClick();
  assert.equal(
    h.calls.fetchAuditEvents.length,
    eventsCallsBeforeRefresh + 1,
    'loadMoreEvents must not fire in the same synchronous frame after load() starts',
  );

  // Settle the refresh so the page returns to idle
  await h.answerLoadAt(1, {
    events: h.makeEvents(0, 50),
    eventTotal: 150,
    eventNextOffset: 50,
  });
  tree = h.render();
  const idleLoadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  assert.equal(idleLoadMoreBtn.props.disabled, false, 'load-more button must re-enable after refresh settles');

  // Paginate Next (offset 50) so load() is in flight with loading=true
  const expandedBeforeNext = expandComposite(tree);
  findOne(expandedBeforeNext, (el) => el.type === 'button' && textOf(el) === 'common.next').props.onClick();
  h.render(); // commits eventOffset=50 and runs useEffect -> load() -> setLoading(true)
  assert.equal(h.calls.fetchAuditEvents.at(-1).args[0].offset, 50, 'Next must trigger load() for offset 50');
  tree = h.render(); // renders with loading=true committed from load()

  // While load() is in flight, load-more must be disabled and direct invocation must be a no-op
  const inFlightLoadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  assert.equal(inFlightLoadMoreBtn.props.disabled, true, 'load-more button must be disabled while load() is in flight');
  const callsDuringLoad = h.calls.fetchAuditEvents.length;
  inFlightLoadMoreBtn.props.onClick();
  idleLoadMoreBtn.props.onClick();
  assert.equal(
    h.calls.fetchAuditEvents.length,
    callsDuringLoad,
    'loadMoreEvents must not issue a stale eventNextOffset fetch while load() is in flight',
  );

  // Resolve the in-flight page-2 load and verify 50 unique rows with no duplicate append
  await h.answerLoadAt(2, {
    events: h.makeEvents(50, 50),
    eventTotal: 150,
    eventNextOffset: 100,
  });
  tree = h.render();
  const rows = findAll(tree, (el) => el.type === 'tr' && el.props?.key != null);
  const uniqueKeys = new Set(rows.map((row) => row.props.key));
  assert.equal(rows.length, 50, 'Events table must render exactly the 50 rows from page 2');
  assert.equal(uniqueKeys.size, 50, 'Events table must not contain duplicate React keys');
  assert.ok(textOf(expandComposite(tree)).includes('51–100 / 150'), 'Pagination should display 51–100 / 150');
  const settledLoadMoreBtn = findOne(tree, (el) => el.type === 'button' && textOf(el) === '加载更多');
  assert.equal(settledLoadMoreBtn.props.disabled, false, 'load-more button must re-enable once load() finishes');
});
