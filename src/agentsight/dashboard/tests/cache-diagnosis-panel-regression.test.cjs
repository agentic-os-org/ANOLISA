const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');
const babel = require('@babel/core');

// Regression tests for CacheDiagnosisPanel range reloads, stale responses,
// unmount cleanup, error-message fallback, and locale-stable fetches.
const CODE = babel.transformFileSync(join(process.cwd(), 'src/components/CacheDiagnosisPanel.tsx'), {
  presets: [
    ['@babel/preset-env', { targets: { node: 'current' } }],
    ['@babel/preset-typescript', { isTSX: true, allExtensions: true }],
    ['@babel/preset-react', { runtime: 'classic' }],
  ],
}).code;

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

const depsChanged = (prev, next) => !prev || !next || prev.length !== next.length
  || prev.some((value, index) => !Object.is(value, next[index]));

function createReactDriver() {
  const slots = [];
  let cursor = 0;
  let pendingEffects = [];

  const hooks = {
    useState(initial) {
      const index = cursor++;
      if (!(index in slots)) {
        const slot = {
          value: typeof initial === 'function' ? initial() : initial,
          writes: 0,
        };
        slot.setter = (update) => {
          slot.value = typeof update === 'function' ? update(slot.value) : update;
          slot.writes += 1;
        };
        slots[index] = slot;
      }
      return [slots[index].value, slots[index].setter];
    },
    useRef(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = { current: initial };
      return slots[index];
    },
    useEffect(fn, deps) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || depsChanged(previous.deps, deps)) {
        pendingEffects.push({ index, fn, deps, previousCleanup: previous?.cleanup });
      }
    },
    useCallback(fn, deps) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || depsChanged(previous.deps, deps)) {
        slots[index] = { value: fn, deps };
      }
      return slots[index].value;
    },
  };

  return {
    slots,
    hooks,
    render(Component, props = {}) {
      cursor = 0;
      pendingEffects = [];
      const element = Component(props);
      const batch = pendingEffects.slice();
      pendingEffects = [];
      for (const effect of batch) {
        if (typeof effect.previousCleanup === 'function') effect.previousCleanup();
      }
      for (const effect of batch) {
        slots[effect.index] = { deps: effect.deps, cleanup: effect.fn() };
      }
      return element;
    },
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

const createElement = (type, props, ...children) => ({
  type,
  props: props || {},
  children: children.flat(Infinity),
});

function walk(node, out = []) {
  if (node === null || node === undefined || typeof node === 'boolean') return out;
  if (Array.isArray(node)) {
    node.forEach((child) => walk(child, out));
    return out;
  }
  if (typeof node !== 'object') return out;
  out.push(node);
  if (Array.isArray(node.children)) walk(node.children, out);
  return out;
}

function textOf(node, out = []) {
  if (node === null || node === undefined || typeof node === 'boolean') return out;
  if (typeof node === 'string' || typeof node === 'number') {
    out.push(String(node));
    return out;
  }
  if (Array.isArray(node)) {
    node.forEach((child) => textOf(child, out));
    return out;
  }
  if (typeof node === 'object' && Array.isArray(node.children)) {
    textOf(node.children, out);
  }
  return out;
}

const renderedText = (tree) => textOf(tree).join(' ');
const hasGroup = (tree, agentName) => walk(tree).some(
  (node) => node.props?.group?.agent_name === agentName,
);

const diagnosis = (agentName, truncated = false) => ({
  truncated,
  groups: [{
    status: 'healthy',
    agent_name: agentName,
    provider: 'provider',
    model: 'model',
  }],
});

function createSetup() {
  const driver = createReactDriver();
  const calls = [];
  const fetchCacheDiagnosis = (...args) => {
    const pending = deferred();
    calls.push({ args, ...pending });
    return pending.promise;
  };
  const reactApi = { createElement, ...driver.hooks };
  const reactStub = { __esModule: true, ...reactApi, default: reactApi };
  let locale = 'en';
  const module = { exports: {} };
  new Function('require', 'module', 'exports', CODE)(
    (name) => {
      if (name === 'react') return reactStub;
      if (name === '../utils/apiClient') return { fetchCacheDiagnosis };
      if (name === '../i18n') {
        return { useI18n: () => ({ t: (key) => `${locale}:${key}` }) };
      }
      throw new Error(`unexpected require from CacheDiagnosisPanel.tsx: ${name}`);
    },
    module,
    module.exports,
  );
  return {
    Component: module.exports.CacheDiagnosisPanel,
    calls,
    driver,
    render: (rangeMs) => driver.render(module.exports.CacheDiagnosisPanel, { rangeMs }),
    setLocale: (value) => { locale = value; },
  };
}

test('range reload clears a truncated diagnosis and old rows before failing', async () => {
  const setup = createSetup();
  setup.render(1000);
  assert.equal(setup.calls.length, 1);
  setup.calls[0].resolve(diagnosis('old-agent', true));
  await settle();

  let tree = setup.render(1000);
  assert.match(renderedText(tree), /cache\.truncated/);
  assert.ok(hasGroup(tree, 'old-agent'));

  setup.render(2000);
  assert.equal(setup.calls.length, 2);
  tree = setup.render(2000);
  assert.match(renderedText(tree), /common\.loading/);
  assert.doesNotMatch(renderedText(tree), /cache\.truncated/);
  assert.ok(!hasGroup(tree, 'old-agent'));

  setup.calls[1].reject(new Error('range failed'));
  await settle();
  tree = setup.render(2000);
  assert.match(renderedText(tree), /range failed/);
  assert.doesNotMatch(renderedText(tree), /cache\.truncated/);
  assert.ok(!hasGroup(tree, 'old-agent'));
});

test('switching range clears the previous error banner while loading', async () => {
  const setup = createSetup();
  setup.render(1000);
  setup.calls[0].reject(new Error('old failure'));
  await settle();

  let tree = setup.render(1000);
  assert.match(renderedText(tree), /old failure/);

  setup.render(2000);
  tree = setup.render(2000);
  assert.match(renderedText(tree), /common\.loading/);
  assert.doesNotMatch(renderedText(tree), /old failure/);

  setup.calls[1].resolve(diagnosis('new-agent'));
  await settle();
  tree = setup.render(2000);
  assert.ok(hasGroup(tree, 'new-agent'));
  assert.doesNotMatch(renderedText(tree), /old failure/);
});

test('a late response from the previous range is ignored', async () => {
  const setup = createSetup();
  setup.render(1000);
  setup.render(2000);
  assert.equal(setup.calls.length, 2);

  setup.calls[0].resolve(diagnosis('stale-agent', true));
  await settle();
  let tree = setup.render(2000);
  assert.match(renderedText(tree), /common\.loading/);
  assert.doesNotMatch(renderedText(tree), /cache\.truncated/);
  assert.ok(!hasGroup(tree, 'stale-agent'));

  setup.calls[1].resolve(diagnosis('fresh-agent'));
  await settle();
  tree = setup.render(2000);
  assert.ok(hasGroup(tree, 'fresh-agent'));
  assert.ok(!hasGroup(tree, 'stale-agent'));
});

test('unmount invalidates pending resolve and reject settlements', async () => {
  const resolveSetup = createSetup();
  resolveSetup.render(1000);
  resolveSetup.driver.unmount();
  const resolveWrites = resolveSetup.driver.slots.slice(0, 2).map((slot) => slot.writes);
  resolveSetup.calls[0].resolve(diagnosis('late-agent', true));
  await settle();
  assert.deepEqual(resolveSetup.driver.slots.slice(0, 2).map((slot) => slot.writes), resolveWrites);
  assert.equal(resolveSetup.driver.slots[0].value, null);
  assert.equal(resolveSetup.driver.slots[1].value, null);

  const rejectSetup = createSetup();
  rejectSetup.render(1000);
  rejectSetup.driver.unmount();
  const rejectWrites = rejectSetup.driver.slots.slice(0, 2).map((slot) => slot.writes);
  rejectSetup.calls[0].reject(null);
  await settle();
  assert.deepEqual(rejectSetup.driver.slots.slice(0, 2).map((slot) => slot.writes), rejectWrites);
  assert.equal(rejectSetup.driver.slots[1].value, null);
});

for (const rejection of [null, undefined, {}, { message: '' }, { message: '   ' }]) {
  test(`rejection ${JSON.stringify(rejection)} falls back to the localized error`, async () => {
    const setup = createSetup();
    setup.render(1000);
    setup.calls[0].reject(rejection);
    await settle();
    const tree = setup.render(1000);
    assert.match(renderedText(tree), /en:cache\.error/);
  });
}

test('an explicit rejection message is preserved', async () => {
  const setup = createSetup();
  setup.render(1000);
  setup.calls[0].reject(new Error('backend offline'));
  await settle();
  const tree = setup.render(1000);
  assert.match(renderedText(tree), /backend offline/);
});

test('locale changes do not refetch and retranslate the fallback error', async () => {
  const setup = createSetup();
  setup.render(1000);
  setup.calls[0].reject({ message: '   ' });
  await settle();
  let tree = setup.render(1000);
  assert.match(renderedText(tree), /en:cache\.error/);
  assert.equal(setup.calls.length, 1);

  setup.setLocale('zh');
  tree = setup.render(1000);
  assert.match(renderedText(tree), /zh:cache\.error/);
  assert.equal(setup.calls.length, 1);
});
