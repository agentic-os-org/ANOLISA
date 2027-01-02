const assert = require('node:assert/strict');
const { join } = require('node:path');
const test = require('node:test');

// Behavioral regression for the ATIF viewer load-ownership fix (#5620):
// the transpiled production page is driven against the hooks driver from
// stale-load-deferred.test.cjs with deferred fetch responses AND deferred
// FileReader callbacks, so tests reproduce the exact interleavings:
//
//   - a network response resolving after a local import must not replace
//     the imported document (the import used to bypass loadRequestIdRef),
//   - two imports completing out of order must keep the newer file,
//   - an invalidated read must not surface an obsolete parse/read error or
//     finish another request's loading state,
//   - a FileReader failure must reach a terminal error callback that
//     releases the loading state of the current import.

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
  const driver = {
    slots,
    render(Component, props = {}) {
      driver._cursor = 0;
      driver._effects = [];
      driver._effectCursor = 0;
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
      const index = driver._effectCursor++;
      const previous = effectDeps[index];
      if (!previous || !deps || deps.some((value, i) => !Object.is(value, previous[i]))) {
        driver._effects.push(fn);
      }
      effectDeps[index] = deps;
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

// The viewer renders rounds through the shared round model that was extracted
// into src/utils/roundModel.ts; the page module cannot be instantiated without
// it, so every behavioural case in this file failed at setup with
// "unexpected require from src/pages/AtifViewerPage.tsx: ../utils/roundModel".
// Transpiled from source (its only imports are `import type`, erased) so the
// page still renders through the real model rather than a hand-written stand-in.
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

// Captures FileReader instances so tests resolve reads by hand.
class FakeFileReader {
  constructor() {
    this.onload = null;
    this.onerror = null;
    FakeFileReader.instances.push(this);
  }
  readAsText(file) {
    this._file = file;
  }
}
FakeFileReader.instances = [];

const atifDoc = (sessionId) => ({
  schema_version: 'ATIF/1.0',
  session_id: sessionId,
  steps: [],
});

class SnapshotApiError extends Error {
  constructor(status) {
    super('Snapshot request failed');
    this.status = status;
  }
}

function renderViewerPage() {
  const snapshotRequests = [];
  const probes = [];
  const { calls, stubs } = deferredFetchStubs([
    'fetchAtifBySession',
    'fetchAtifByConversation',
    'fetchTrajectoryAtif',
    'fetchSessionSavings',
  ]);
  const driver = createHooksDriver();
  const urlParams = new URLSearchParams('');
  const setParams = (next) => {
    const replacement = new URLSearchParams(next);
    for (const key of [...urlParams.keys()]) urlParams.delete(key);
    for (const [key, value] of replacement) urlParams.set(key, value);
  };
  const moduleStubs = {
    'react-router-dom': { useSearchParams: () => [urlParams, setParams] },
    '../i18n': {
      useI18n: () => ({ t: (key) => key }),
      useLocaleTag: () => 'en',
    },
    '../utils/roundModel': roundModel,
    '../utils/savings': savingsModule,
    '../utils/apiClient': { ...stubs, ApiRequestError: SnapshotApiError },
    '../utils/wsCkpt': {
      fetchWorkspaceSnapshots: (kind, id, signal) => new Promise((resolve, reject) => {
        snapshotRequests.push({ kind, id, signal, resolve, reject });
      }),
      canUnlockWorkspaceSnapshots: async (...args) => { probes.push(args); return false; },
      snapshotsMatchDocument: (batch, doc) => JSON.stringify(batch.trajectory.steps) === JSON.stringify(doc.steps),
    },
    '../components/WorkspaceSnapshotDialog': componentStub('WorkspaceSnapshotDialog'),
    '../components/SubagentGraph': componentStub('SubagentGraph'),
    '../components/CausalAttributionPanel': componentStub('CausalAttributionPanel'),
    '../utils/trajectoryTree': {
      buildTrajectoryTree: () => null,
      findNodeByPath: () => ({ doc: null }),
      findNodeByRef: () => null,
      encodeNodePath: (p) => p.join('/'),
      decodeNodePath: (s) => (s ? s.split('/') : []),
    },
  };
  global.FileReader = FakeFileReader;
  const pageModule = loadPageModule('src/pages/AtifViewerPage.tsx', moduleStubs, driver);
  const page = pageModule.AtifViewerPage;
  assert.equal(typeof page, 'function', 'AtifViewerPage must be a component');
  const rendered = driver.render(page);
  // Sanity: the hook-slot map must match the page's real hook order.
  assert.equal(driver.slots[4] !== undefined && 'setter' in driver.slots[4], true,
    'slot 4 must be the doc state');
  assert.equal(typeof driver.slots[14].value.current, 'number',
    'slot 14 must be the load request-id ref');
  return {
    calls, driver, rendered, urlParams, snapshotRequests, probes,
    render: () => driver.render(page),
    handleLoad: rendered.callbacks[3],
    handleFileImport: rendered.callbacks[4],
  };
}

test('mounted viewer follows URL target changes without reloading node navigation', async () => {
  const viewer = renderViewerPage();
  for (const effect of viewer.rendered.effects) effect();
  viewer.urlParams.set('type', 'conversation');
  viewer.urlParams.set('id', 'first');
  for (const effect of viewer.render().effects) effect();
  assert.equal(viewer.calls.fetchAtifByConversation.length, 1);
  viewer.urlParams.set('id', 'second');
  for (const effect of viewer.render().effects) effect();
  assert.equal(viewer.calls.fetchAtifByConversation.length, 2);
  viewer.calls.fetchAtifByConversation[1].resolve(atifDoc('second'));
  await settle();
  viewer.calls.fetchAtifByConversation[0].resolve(atifDoc('first'));
  await settle();
  assert.equal(viewer.driver.slots[4].value.session_id, 'second');
  viewer.urlParams.set('node', 'child');
  for (const effect of viewer.render().effects) effect();
  assert.equal(viewer.calls.fetchAtifByConversation.length, 2);
});

test('session URL loads a collected trajectory when the captured store returns 500', async () => {
  const viewer = renderViewerPage();
  viewer.urlParams.set('type', 'session');
  viewer.urlParams.set('id', 'collected');
  for (const effect of viewer.render().effects) effect();

  assert.deepEqual(viewer.calls.fetchAtifBySession[0].args, ['collected']);
  viewer.calls.fetchAtifBySession[0].reject(
    Object.assign(new Error('GenAI store unavailable'), { status: 500 }),
  );
  await settle();
  assert.equal(viewer.calls.fetchTrajectoryAtif.length, 1);
  assert.deepEqual(viewer.calls.fetchTrajectoryAtif[0].args, ['collected']);
  viewer.calls.fetchTrajectoryAtif[0].resolve(atifDoc('collected'));
  await settle();

  assert.equal(viewer.driver.slots[4].value.session_id, 'collected');
  assert.equal(viewer.driver.slots[5].value, false);
  assert.equal(viewer.driver.slots[6].value, null);
});

test('session load preserves the captured error if the collected copy is missing', async () => {
  const viewer = renderViewerPage();
  const pending = viewer.handleLoad('session', 'missing');
  viewer.calls.fetchAtifBySession[0].reject(
    Object.assign(new Error('GenAI store unavailable'), { status: 500 }),
  );
  await settle();
  assert.equal(viewer.calls.fetchTrajectoryAtif.length, 1);
  viewer.calls.fetchTrajectoryAtif[0].reject(Object.assign(new Error('Missing'), { status: 404 }));
  await pending;

  assert.equal(viewer.driver.slots[4].value, null);
  assert.equal(viewer.driver.slots[5].value, false);
  assert.equal(viewer.driver.slots[6].value, 'GenAI store unavailable');
});

test('missing capture and collected copy still report that the session was not found', async () => {
  const viewer = renderViewerPage();
  const pending = viewer.handleLoad('session', 'missing');
  viewer.calls.fetchAtifBySession[0].reject(Object.assign(new Error('Missing'), { status: 404 }));
  await settle();
  assert.equal(viewer.calls.fetchTrajectoryAtif.length, 1);
  viewer.calls.fetchTrajectoryAtif[0].reject(Object.assign(new Error('Missing'), { status: 404 }));
  await pending;

  assert.equal(viewer.driver.slots[4].value, null);
  assert.equal(viewer.driver.slots[6].value, 'atif.sessionNotFound');
});

test('session load uses a successful capture without requesting a collected copy', async () => {
  const viewer = renderViewerPage();
  const pending = viewer.handleLoad('session', 'captured');
  const captured = { ...atifDoc('captured'), final_metrics: { total_prompt_tokens: 42 } };
  viewer.calls.fetchAtifBySession[0].resolve(captured);
  await pending;

  assert.deepEqual(viewer.driver.slots[4].value, captured);
  assert.equal(viewer.calls.fetchTrajectoryAtif.length, 0);
});

test('session load keeps non-fallback client errors without requesting a collected copy', async () => {
  const viewer = renderViewerPage();
  const pending = viewer.handleLoad('session', 'unavailable');
  viewer.calls.fetchAtifBySession[0].reject(
    Object.assign(new Error('Invalid session'), { status: 400 }),
  );
  await pending;

  assert.equal(viewer.driver.slots[6].value, 'Invalid session');
  assert.equal(viewer.calls.fetchTrajectoryAtif.length, 0);
});

test('explicit loads and successful imports do not trigger duplicate URL requests', async () => {
  const viewer = renderViewerPage();
  for (const effect of viewer.rendered.effects) effect();
  const pending = viewer.handleLoad('conversation', 'manual');
  for (const effect of viewer.render().effects) effect();
  assert.equal(viewer.calls.fetchAtifByConversation.length, 1);
  viewer.calls.fetchAtifByConversation[0].resolve(atifDoc('manual'));
  await pending;
  viewer.handleFileImport({ target: { files: [{ name: 'local.json' }], value: 'local.json' } });
  FakeFileReader.instances.at(-1).onload({ target: { result: JSON.stringify(atifDoc('local')) } });
  for (const effect of viewer.render().effects) effect();
  assert.equal(viewer.driver.slots[4].value.session_id, 'local');
  assert.equal(viewer.calls.fetchAtifByConversation.length, 1);
});

test('clearing a URL target invalidates its pending response', async () => {
  const viewer = renderViewerPage();
  for (const effect of viewer.rendered.effects) effect();
  viewer.urlParams.set('type', 'conversation');
  viewer.urlParams.set('id', 'pending');
  for (const effect of viewer.render().effects) effect();
  viewer.urlParams.delete('type');
  viewer.urlParams.delete('id');
  for (const effect of viewer.render().effects) effect();
  viewer.calls.fetchAtifByConversation[0].resolve(atifDoc('obsolete'));
  await settle();
  assert.equal(viewer.driver.slots[4].value, null);
  assert.equal(viewer.driver.slots[5].value, false);
});


// TokenSavingsPage and AtifViewerPage render savings rates through the shared
// src/utils/savings.ts; transpiled from source so the page still runs the real
// formula rather than a hand-written stand-in.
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
    if (name === '../utils/trajectoryTextFilter') return loadPageModule('src/utils/trajectoryTextFilter.ts', moduleStubs, driver);
    if (name === '../utils/optimizationStrategies') return loadPageModule('src/utils/optimizationStrategies.ts', moduleStubs, driver);
    if (name === '../utils/download') return loadPageModule('src/utils/download.ts', moduleStubs, driver);
    throw new Error(`unexpected require from ${relativePath}: ${name}`);
  };
  const fn = new Function('require', 'module', 'exports', code);
  fn(requireStub, module, module.exports);
  return module.exports;
}

function importFile(handleFileImport, name, payload) {
  FakeFileReader.instances.length = 0;
  handleFileImport({
    target: { files: [{ name }], value: 'sentinel' },
  });
  assert.equal(FakeFileReader.instances.length, 1, 'the import must start one FileReader read');
  return FakeFileReader.instances[0];
}

const snapshotBatch = (doc, id) => ({
  trajectory: doc,
  scope: { ws_id: 'ws-1', path: '/workspace', snapshot_count: 1 },
  step_snapshots: { '1': [{ id, workspace: 'ws-1', meta: { created_at: '2026-01-01T00:00:00Z' } }] },
});
const loadedSnapshotBatch = (driver) => driver.slots.find((slot) => slot?.value?.scope?.ws_id === 'ws-1'
  && slot.value.step_snapshots)?.value;

async function requestSnapshots(ctx, id) {
  const doc = atifDoc(id);
  const pending = ctx.handleLoad('conversation', id);
  ctx.calls.fetchAtifByConversation.at(-1).resolve(doc);
  await pending;
  return { ...ctx.snapshotRequests.at(-1), trajectory: doc };
}

function viewerText(ctx) {
  const text = (node) => {
    if (typeof node === 'string') return node;
    if (Array.isArray(node)) return node.map(text).join(' ');
    return node?.children ? text(node.children) : '';
  };
  return text(ctx.render().element);
}

test('snapshot availability distinguishes missing bindings, missing service and empty associations', async () => {
  const ctx = renderViewerPage();
  for (const [reason, key] of [
    ['workspace_unresolved', 'snapshot.unresolved'],
    ['ws_ckpt_incompatible', 'snapshot.incompatible'],
  ]) {
    const { resolve, trajectory } = await requestSnapshots(ctx, reason);
    resolve({ trajectory, scope: null, reason, step_snapshots: {} });
    await settle();
    assert.ok(viewerText(ctx).includes(key));
    assert.doesNotMatch(viewerText(ctx), /snapshot\.workspace/);
  }

  const empty = await requestSnapshots(ctx, 'empty');
  assert.doesNotMatch(viewerText(ctx), /snapshot\./);
  empty.resolve({ ...snapshotBatch(empty.trajectory, 'unused'), step_snapshots: {} });
  await settle();
  // The workspace contains a snapshot but none are associated with this trajectory.
  assert.match(viewerText(ctx), /snapshot\.noMatches/);
  assert.match(viewerText(ctx), /snapshot\.workspace/);

  const populated = await requestSnapshots(ctx, 'populated');
  populated.resolve(snapshotBatch(populated.trajectory, 'snap'));
  await settle();
  assert.doesNotMatch(viewerText(ctx), /snapshot\.noMatches/);
  assert.match(viewerText(ctx), /snapshot\.workspace/);
});

test('only a current snapshot list failure reports an error on the trajectory', async () => {
  const ctx = renderViewerPage();
  const stale = await requestSnapshots(ctx, 'stale');
  const failed = await requestSnapshots(ctx, 'failed');
  failed.reject(new SnapshotApiError(502));
  await settle();
  assert.match(viewerText(ctx), /snapshot\.listFailed/);
  assert.match(viewerText(ctx), /atif\.interactionTrajectory/);

  const replaced = await requestSnapshots(ctx, 'replacement');
  replaced.resolve({ ...snapshotBatch({ steps: [{ step_id: 2 }] }, 'other'), step_snapshots: {} });
  stale.reject(new SnapshotApiError(502));
  await settle();
  assert.doesNotMatch(viewerText(ctx), /snapshot\./);

  const partial = await requestSnapshots(ctx, 'partial');
  partial.resolve({
    ...snapshotBatch(partial.trajectory, 'unused'),
    step_snapshots: {},
    completeness: { complete: false, next_cursor: null },
  });
  await settle();
  assert.match(viewerText(ctx), /snapshot\.listFailed/);
  assert.doesNotMatch(viewerText(ctx), /snapshot\.(?:noMatches|workspace)/);

  for (const status of [403, 404, 401]) {
    const request = await requestSnapshots(ctx, String(status));
    request.reject(new SnapshotApiError(status));
    await settle();
    assert.doesNotMatch(viewerText(ctx), /snapshot\./);
  }
  assert.equal(ctx.probes.length, 1);
  assert.equal(ctx.probes[0][1], '401');
});

test('clearing the URL aborts pending snapshots and discards visible snapshot associations', async () => {
  const ctx = renderViewerPage();
  ctx.rendered.effects.forEach(effect => effect());
  const load = async (id) => {
    ctx.urlParams.set('type', 'session');
    ctx.urlParams.set('id', id);
    ctx.render().effects.forEach(effect => effect());
    const doc = { ...atifDoc(id), steps: [{ step_id: 1, source: 'agent', message: id }] };
    ctx.calls.fetchAtifBySession.at(-1).resolve(doc);
    await settle();
    return doc;
  };
  const clear = () => {
    ctx.urlParams.delete('type');
    ctx.urlParams.delete('id');
    ctx.render().effects.forEach(effect => effect());
  };

  const pendingDoc = await load('pending-snapshots');
  const pending = ctx.snapshotRequests.at(-1);
  assert.equal(pending.signal.aborted, false);
  clear();
  assert.equal(pending.signal.aborted, true, 'navigation must cancel snapshot network work');
  pending.resolve(snapshotBatch(pendingDoc, 'late-snapshot'));
  await settle();
  assert.equal(ctx.driver.slots[4].value, null);
  assert.equal(loadedSnapshotBatch(ctx.driver), undefined, 'late snapshots must not restore a cleared target');

  const visibleDoc = await load('visible-snapshots');
  ctx.snapshotRequests.at(-1).resolve(snapshotBatch(visibleDoc, 'visible-snapshot'));
  await settle();
  assert.equal(loadedSnapshotBatch(ctx.driver)?.step_snapshots['1'][0].id, 'visible-snapshot');
  clear();
  assert.equal(ctx.driver.slots[4].value, null);
  assert.equal(loadedSnapshotBatch(ctx.driver), undefined, 'clearing a target must release existing associations');
  assert.equal(ctx.calls.fetchAtifBySession.length, 2, 'clearing targets must not issue replacement loads');
});

const completeRead = (reader, payload) =>
  reader.onload({ target: { result: payload } });

test('atif viewer: changing the URL in the same tab loads the new trajectory and its snapshots', async () => {
  const ctx = renderViewerPage();
  const changeUrl = (id) => {
    ctx.urlParams.set('type', 'session');
    ctx.urlParams.set('id', id);
    ctx.render().effects.forEach(effect => effect());
  };

  changeUrl('old-session');
  ctx.calls.fetchAtifBySession[0].resolve(atifDoc('old-session'));
  await settle();
  changeUrl('new-session');
  assert.equal(ctx.calls.fetchAtifBySession[1].args[0], 'new-session');
  ctx.calls.fetchAtifBySession[1].resolve(atifDoc('new-session'));
  await settle();
  assert.equal(ctx.driver.slots[4].value.session_id, 'new-session');
  assert.deepEqual(ctx.snapshotRequests.map(({ id }) => id), ['old-session', 'new-session']);

  changeUrl('new-session');
  assert.equal(ctx.calls.fetchAtifBySession.length, 2);
});

test('atif viewer: a late network response must not replace an imported document', async () => {
  const ctx = renderViewerPage();
  const network = ctx.handleLoad('session', 'net-session');
  assert.equal(ctx.calls.fetchAtifBySession.length, 1,
    'handleLoad must issue the session fetch');
  assert.equal(ctx.driver.slots[5].value, true, 'the network load starts loading');

  // The user imports a local document while the request is in flight.
  const reader = importFile(ctx.handleFileImport, 'local.json', JSON.stringify(atifDoc('imported-doc')));
  completeRead(reader, JSON.stringify(atifDoc('imported-doc')));
  await settle();
  assert.equal(ctx.driver.slots[4].value.session_id, 'imported-doc',
    'the import must land while the request is pending');

  // The older network response resolves LAST.
  ctx.calls.fetchAtifBySession[0].resolve(atifDoc('network-doc'));
  await network;
  await settle();
  await settle();

  assert.equal(ctx.driver.slots[4].value.session_id, 'imported-doc',
    'the late network response must not replace the imported document');
  assert.equal(ctx.driver.slots[5].value, false,
    'the import must own the loading state');
  assert.equal(ctx.driver.slots[6].value, null, 'no error may surface');
});

test('atif viewer: an import completing after a newer network load must not clobber it', async () => {
  const ctx = renderViewerPage();
  const reader = importFile(ctx.handleFileImport, 'old.json', JSON.stringify(atifDoc('old-import')));

  // A network load supersedes the pending import and completes first.
  const network = ctx.handleLoad('session', 'net-session');
  ctx.calls.fetchAtifBySession[0].resolve(atifDoc('network-doc'));
  await network;
  await settle();
  await settle();
  assert.equal(ctx.driver.slots[4].value.session_id, 'network-doc',
    'the newer network load must own the document');

  // The stale import read completes LAST with valid JSON.
  completeRead(reader, JSON.stringify(atifDoc('old-import')));
  await settle();

  assert.equal(ctx.driver.slots[4].value.session_id, 'network-doc',
    'the invalidated read must not replace the document');
  assert.equal(ctx.driver.slots[6].value, null,
    'the invalidated read must not surface an obsolete error');
  assert.equal(ctx.driver.slots[5].value, false,
    'the invalidated read must not touch the loading state');
});

test('atif viewer: out-of-order imports keep the newer file', async () => {
  const ctx = renderViewerPage();
  const first = importFile(ctx.handleFileImport, 'a.json', JSON.stringify(atifDoc('file-a')));

  // A second import supersedes the first and completes immediately.
  const second = importFile(ctx.handleFileImport, 'b.json', JSON.stringify(atifDoc('file-b')));
  completeRead(second, JSON.stringify(atifDoc('file-b')));
  await settle();
  assert.equal(ctx.driver.slots[4].value.session_id, 'file-b');

  // The older read lands last.
  completeRead(first, JSON.stringify(atifDoc('file-a')));
  await settle();

  assert.equal(ctx.driver.slots[4].value.session_id, 'file-b',
    'the older import must not overwrite the newer file');
  assert.equal(ctx.driver.slots[5].value, false, 'loading must be released');
});

test('atif viewer: an invalidated read error must stay silent', async () => {
  const ctx = renderViewerPage();
  // First import carries malformed JSON and never completes...
  const stale = importFile(ctx.handleFileImport, 'broken.json', 'not json at all');

  // ...while a newer import completes successfully.
  const fresh = importFile(ctx.handleFileImport, 'good.json', JSON.stringify(atifDoc('good-doc')));
  completeRead(fresh, JSON.stringify(atifDoc('good-doc')));
  await settle();
  assert.equal(ctx.driver.slots[4].value.session_id, 'good-doc');

  // The stale read completes with malformed content and then fails on read.
  completeRead(stale, 'not json at all');
  await settle();
  assert.equal(ctx.driver.slots[6].value, null,
    'an obsolete parse error must not surface for the invalidated read');
  assert.equal(ctx.driver.slots[4].value.session_id, 'good-doc',
    'the invalidated read must not replace the document');
  assert.equal(ctx.driver.slots[5].value, false,
    'the invalidated read must not finish another request\'s loading state');

  if (typeof stale.onerror === 'function') {
    stale.onerror(new Error('read failed'));
    await settle();
    assert.equal(ctx.driver.slots[6].value, null,
      'an invalidated read failure must stay silent');
    assert.equal(ctx.driver.slots[5].value, false);
  }
});

test('atif viewer: a terminal read failure reports an error and releases loading', async () => {
  const ctx = renderViewerPage();
  const reader = importFile(ctx.handleFileImport, 'locked.json', '');
  assert.equal(typeof reader.onerror, 'function',
    'the import must register a terminal FileReader error callback');

  reader.onerror(new Error('read failed'));
  await settle();

  assert.equal(ctx.driver.slots[6].value, 'atif.loadFailed',
    'the read failure must surface an error');
  assert.equal(ctx.driver.slots[5].value, false,
    'the failed import must release the loading state');
});

const savingsDetail = (sessionId) => ({
  session_id: sessionId,
  stats_available: true,
  total_original_tokens: 1000,
  total_actual_tokens: 400,
  total_compounded_saved: 600,
  savings_rate: 0.6,
  items: [],
});

test("atif viewer: loading another trajectory clears the previous trajectory's savings", async () => {
  const ctx = renderViewerPage();

  const first = ctx.handleLoad('session', 'session-a');
  assert.equal(ctx.calls.fetchAtifBySession.length, 1, 'the first load must issue its fetch');
  ctx.calls.fetchAtifBySession[0].resolve(atifDoc('session-a'));
  await first;
  await settle();
  assert.equal(ctx.calls.fetchSessionSavings.length, 1,
    'a document that names a session must ask for its savings');
  ctx.calls.fetchSessionSavings[0].resolve(savingsDetail('session-a'));
  await settle();
  assert.equal(ctx.driver.slots[7].value.total_compounded_saved, 600,
    "the first trajectory's savings must reach the card");

  // A document without a session has nobody to ask, so no later request can
  // correct the card: the load itself has to drop the previous numbers.
  const second = ctx.handleLoad('conversation', 'conversation-b');
  assert.equal(ctx.calls.fetchAtifByConversation.length, 1, 'the second load must issue its fetch');
  ctx.calls.fetchAtifByConversation[0].resolve({ schema_version: 'ATIF/1.0', steps: [] });
  await second;
  await settle();

  assert.equal(ctx.calls.fetchSessionSavings.length, 1,
    'a document without a session must not ask for savings');
  assert.equal(ctx.driver.slots[7].value, null,
    "the previous trajectory's savings must not stay on screen");
});

test("atif viewer: importing a document clears the previous trajectory's savings", async () => {
  const ctx = renderViewerPage();

  const network = ctx.handleLoad('session', 'session-a');
  ctx.calls.fetchAtifBySession[0].resolve(atifDoc('session-a'));
  await network;
  await settle();
  ctx.calls.fetchSessionSavings[0].resolve(savingsDetail('session-a'));
  await settle();
  assert.equal(ctx.driver.slots[7].value.session_id, 'session-a',
    "the network load's savings must land first");

  const reader = importFile(ctx.handleFileImport, 'local.json', JSON.stringify(atifDoc('imported-doc')));
  completeRead(reader, JSON.stringify(atifDoc('imported-doc')));
  await settle();

  assert.equal(ctx.driver.slots[4].value.session_id, 'imported-doc', 'the import must land');
  assert.equal(ctx.driver.slots[7].value, null,
    "an import must not keep the previous trajectory's savings");
});

test('atif viewer: snapshot association requires an exact match with the loaded Step document', async () => {
  const ctx = renderViewerPage();
  const loaded = { ...atifDoc('loaded'), steps: [{ step_id: 1, source: 'agent', message: 'loaded' }] };
  const other = { ...atifDoc('other'), steps: [{ step_id: 1, source: 'agent', message: 'other' }] };
  const request = ctx.handleLoad('session', 'loaded');
  ctx.calls.fetchAtifBySession[0].resolve(loaded);
  await request;
  await settle();
  assert.equal(ctx.snapshotRequests.length, 1);
  ctx.snapshotRequests[0].resolve(snapshotBatch(other, 'wrong-document-snapshot'));
  await settle();
  assert.equal(loadedSnapshotBatch(ctx.driver), undefined,
    'snapshots for a different Step document must not attach to the current trajectory');
});

test('atif viewer: late snapshot batches cannot replace a newer load or attach after local import', async () => {
  const ctx = renderViewerPage();
  const older = { ...atifDoc('older'), steps: [{ step_id: 1, source: 'agent', message: 'older' }] };
  const newer = { ...atifDoc('newer'), steps: [{ step_id: 1, source: 'agent', message: 'newer' }] };
  const firstLoad = ctx.handleLoad('session', 'older');
  ctx.calls.fetchAtifBySession[0].resolve(older);
  await firstLoad;
  await settle();
  const secondLoad = ctx.handleLoad('session', 'newer');
  assert.equal(ctx.snapshotRequests[0].signal.aborted, true);
  ctx.calls.fetchAtifBySession[1].resolve(newer);
  await secondLoad;
  await settle();
  assert.equal(ctx.snapshotRequests.length, 2);

  ctx.snapshotRequests[1].resolve(snapshotBatch(newer, 'newer-snapshot'));
  await settle();
  assert.equal(loadedSnapshotBatch(ctx.driver)?.step_snapshots['1'][0].id, 'newer-snapshot');
  ctx.snapshotRequests[0].resolve(snapshotBatch(older, 'stale-snapshot'));
  await settle();
  assert.equal(loadedSnapshotBatch(ctx.driver)?.step_snapshots['1'][0].id, 'newer-snapshot',
    'the batch from the superseded load must not overwrite current associations');

  const pending = ctx.handleLoad('session', 'superseded-by-import');
  const remote = { ...atifDoc('superseded-by-import'), steps: [{ step_id: 1, source: 'agent', message: 'remote' }] };
  ctx.calls.fetchAtifBySession[2].resolve(remote);
  await pending;
  await settle();
  assert.equal(ctx.snapshotRequests.length, 3);
  const local = { ...atifDoc('new-local'), steps: [{ step_id: 1, source: 'agent', message: 'new local' }] };
  const reader = importFile(ctx.handleFileImport, 'new-local.json', JSON.stringify(local));
  assert.equal(ctx.snapshotRequests[2].signal.aborted, true);
  completeRead(reader, JSON.stringify(local));
  ctx.snapshotRequests[2].resolve(snapshotBatch(remote, 'after-import-snapshot'));
  await settle();
  assert.equal(ctx.driver.slots[4].value.session_id, 'new-local');
  assert.equal(loadedSnapshotBatch(ctx.driver), undefined,
    'a late matching batch from a network load must not attach to an imported document');
});

const sampleRiskHealth = {
  ready: true,
  backend: 'actplane',
  capabilities: {
    max_active_bindings: 1, credential_observe: true, credential_audit: true,
    credential_enforce: true, file_read_protection: true, policy_handoff: true,
    alternate_pid_retarget: false, test_development: false,
  },
  message: null,
};
const sampleRiskBinding = {
  request: {
    binding_id: 'binding-1', agent_id: 'agent-1', session_id: 'sess-1',
    policy_id: 'policy-1', policy_revision: '1', root_pid: 4242,
    policy_dsl: 'block open file "/tmp/secret" if AGENT', policy_mode: 'enforce',
  },
  state: 'enforced',
  message: null,
};
const sampleRiskViolation = {
  event_id: 'event-1', binding_id: 'binding-1', agent_id: 'agent-1',
  session_id: 'sess-1', policy_id: 'policy-1', policy_revision: '1',
  pid: 4242, ppid: null, process_start_time: 0, operation: 'open',
  target: '/tmp/secret', effect: 'block', blocked: true, killed: false,
  rule_id: null, reason: 'blocked secret access', actplane_revision: '1',
  occurred_at_ns: 1_700_000_000_000_000_000, observed_at_ns: 1_700_000_000_000_000_000,
  case_id: 'case-1',
};

function collectNodes(node, predicate, out = []) {
  if (node == null || typeof node !== 'object') return out;
  if (Array.isArray(node)) {
    for (const child of node) collectNodes(child, predicate, out);
    return out;
  }
  if (predicate(node)) out.push(node);
  return collectNodes(node.children, predicate, out);
}

function renderRiskPage() {
  const driver = createHooksDriver();
  const { calls, stubs } = deferredFetchStubs([
    'fetchEnforcementHealth',
    'fetchEnforcementBindings',
    'fetchEnforcementViolations',
  ]);
  const { RiskEnforcementPage } = loadPageModule('src/pages/RiskEnforcementPage.tsx', {
    'react-router-dom': { useSearchParams: () => [new URLSearchParams(), () => {}] },
    '../i18n': { useI18n: () => ({ t: (key) => key }), useLocaleTag: () => 'en-US' },
    '../utils/apiClient': {
      ...stubs,
      createCredentialBinding: async () => {},
      createFileReadBinding: async () => {},
      detachEnforcementBinding: async () => {},
      enforcementSupportsMode: () => true,
      enforcementViolationTotal: (violations) => violations.length,
    },
    '../utils/enforcementMode': {
      effectiveBindingMode: (req) => req.policy_mode ?? 'observe',
      firstCorrelatedCaseId: (violations) => violations.find((v) => v.case_id)?.case_id,
    },
    '../components/Pagination': componentStub('Pagination'),
  }, driver);
  const rows = (el, prefix) => collectNodes(
    el,
    (n) => n.type === 'tr' && typeof n.props?.key === 'string' && n.props.key.startsWith(prefix),
  );
  const submit = (el) => collectNodes(el, (n) => n.type === 'button' && n.props?.type === 'submit')[0];
  return { driver, calls, render: () => driver.render(RiskEnforcementPage), rows, submit };
}

test('risk-enforcement: rejected bindings or violations reload clears stale rows and unmount drops late settlements', async () => {
  const ctx = renderRiskPage();
  let rendered = ctx.render();
  rendered.effects[0]();
  ctx.calls.fetchEnforcementHealth[0].resolve(sampleRiskHealth);
  ctx.calls.fetchEnforcementBindings[0].resolve({ bindings: [sampleRiskBinding] });
  ctx.calls.fetchEnforcementViolations[0].resolve({ violations: [sampleRiskViolation] });
  await settle();
  rendered = ctx.render();
  assert.equal(ctx.rows(rendered.element, 'binding-').length, 1);
  assert.equal(ctx.rows(rendered.element, 'event-').length, 1);
  assert.equal(ctx.submit(rendered.element).props.disabled, true);
  rendered.callbacks[0]();
  ctx.calls.fetchEnforcementHealth[1].resolve(sampleRiskHealth);
  ctx.calls.fetchEnforcementBindings[1].reject(new Error('bindings unavailable'));
  ctx.calls.fetchEnforcementViolations[1].resolve({ violations: [sampleRiskViolation] });
  await settle();
  rendered = ctx.render();
  assert.equal(ctx.rows(rendered.element, 'binding-').length, 0);
  assert.equal(ctx.rows(rendered.element, 'event-').length, 1);
  assert.equal(ctx.submit(rendered.element).props.disabled, false);
  assert.equal(ctx.driver.slots[4].value, 'bindings unavailable');
  rendered.callbacks[0]();
  ctx.calls.fetchEnforcementHealth[2].resolve(sampleRiskHealth);
  ctx.calls.fetchEnforcementBindings[2].resolve({ bindings: [sampleRiskBinding] });
  ctx.calls.fetchEnforcementViolations[2].reject(new Error('violations unavailable'));
  await settle();
  rendered = ctx.render();
  assert.equal(ctx.rows(rendered.element, 'binding-').length, 1);
  assert.equal(ctx.rows(rendered.element, 'event-').length, 0);
  assert.equal(ctx.submit(rendered.element).props.disabled, true);
  assert.equal(ctx.driver.slots[5].value, 'violations unavailable');
  const unmounted = renderRiskPage();
  const cleanup = unmounted.render().effects[0]();
  assert.equal(typeof cleanup, 'function', 'initial loadAll effect must return unmount cleanup');
  cleanup();
  unmounted.calls.fetchEnforcementHealth[0].resolve(sampleRiskHealth);
  unmounted.calls.fetchEnforcementBindings[0].resolve({ bindings: [sampleRiskBinding] });
  unmounted.calls.fetchEnforcementViolations[0].reject(new Error('late error'));
  await settle();
  assert.equal(unmounted.driver.slots[0].value, null);
  assert.deepEqual(unmounted.driver.slots[1].value, []);
  assert.equal(unmounted.driver.slots[5].value, '');
});
