const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { runInNewContext } = require('node:vm');
const test = require('node:test');

// Exercise the compiled cards through the handles used by the page's Save
// button. Delay only configuration I/O; keep state and effect dependencies.
async function card(kind, { refreshStatus, persistLimit } = {}) {
  const pending = [], submitted = [];
  const storageHooks = { states: [], effects: [], callbacks: [] };
  const pageHooks = { states: [], effects: [], callbacks: [] };
  let states, effects, callbacks;
  let stateIndex, effectIndex, callbackIndex, renderCard;
  let resolveLoad, rejectLoad;
  let reads = 0;
  const loaded = new Promise((resolve, reject) => { resolveLoad = resolve; rejectLoad = reject; });
  const ref = { current: null };
  const t = (key, params) => key + (params ? JSON.stringify(params) : '');
  const react = {
    forwardRef(render) { renderCard = () => render({}, ref); return renderCard; },
    useImperativeHandle(handle, create) { handle.current = create(); },
    useRef(initial) {
      const index = stateIndex++;
      if (!(index in states)) states[index] = { current: initial };
      return states[index];
    },
    useState(initial) {
      const index = stateIndex++;
      const slots = states;
      if (!(index in slots)) slots[index] = initial;
      return [slots[index], (value) => { slots[index] = typeof value === 'function' ? value(slots[index]) : value; }];
    },
    useEffect(callback, deps) {
      const index = effectIndex++;
      if (!effects[index] || deps.some((dep, i) => !Object.is(dep, effects[index][i]))) pending.push(callback);
      effects[index] = deps;
    },
    useCallback(callback, deps) {
      const index = callbackIndex++;
      if (!callbacks[index] || deps.some((dep, i) => !Object.is(dep, callbacks[index].deps[i]))) {
        callbacks[index] = { callback, deps };
      }
      return callbacks[index].callback;
    },
  };
  const exports = {};
  const ModelCard = () => null;
  runInNewContext(readFileSync(kind !== 'llm'
    ? process.env.AGENTSIGHT_SETTINGS_PAGE_BUILD : process.env.AGENTSIGHT_LLM_CONFIG_BUILD, 'utf8'), {
    exports,
    require(name) {
      if (name === 'react') return react;
      if (name === 'react/jsx-runtime') return {
        jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }),
      };
      if (name === '../i18n') return { useI18n: () => ({ t }) };
      if (name === '../components/OptimizationSettings') return { LlmConfigForm: ModelCard };
      if (name === '../utils/apiClient') return {
        fetchStorageStatus: () => reads++ === 0 ? loaded
          : refreshStatus ? refreshStatus() : Promise.resolve({ total_physical_bytes: 1024 }),
        fetchOptimizeConfig: () => loaded,
        async saveStorageLimit(value) { submitted.push(value); if (persistLimit) await persistLimit(value); },
        async saveOptimizeConfig(value) { submitted.push(value); return value; },
      };
      throw new Error(`Unexpected card dependency: ${name}`);
    },
  });
  function beginRender(hooks) {
    ({ states, effects, callbacks } = hooks);
    stateIndex = effectIndex = callbackIndex = 0;
  }
  function render() {
    if (kind === 'page') {
      beginRender(pageHooks);
      const page = exports.SettingsPage();
      beginRender(storageHooks);
      const storage = nodes(page).find((node) => node.type === renderCard);
      storage.props.children = renderCard();
      storage.props.ref.current = ref.current;
      nodes(page).find((node) => node.type === ModelCard).props.ref.current = {
        save: async () => true,
      };
      return page;
    }
    beginRender(storageHooks);
    return renderCard();
  }
  async function settle() {
    render();
    while (pending.length) {
      for (const effect of pending.splice(0)) effect();
      await new Promise(setImmediate);
      render();
    }
    await new Promise(setImmediate);
    return render();
  }
  function nodes(node) {
    if (!node || typeof node !== 'object') return [];
    return [node, ...[node.props?.children].flat(Infinity).flatMap(nodes)];
  }
  await settle();
  return {
    submitted,
    async load(value) { resolveLoad(value); await settle(); },
    async fail() { rejectLoad('configuration unavailable'); await settle(); },
    async save() { render(); const result = await ref.current.save(); await settle(); return result; },
    input(value) {
      const page = render();
      const input = nodes(page).find((node) => node.props?.id === 'storage-limit-mb');
      const event = { target: { value } };
      if (kind === 'page') {
        for (const ancestor of nodes(page).filter((node) => node !== input && nodes(node).includes(input))) {
          ancestor.props?.onChangeCapture?.(event);
        }
      }
      input.props.onChange(event);
    },
    clickSave() {
      const button = nodes(render()).find((node) => node.type === 'button'
        && node.props.children === 'comp.settings.save');
      assert.ok(button);
      button.props.onClick();
    },
    value: () => nodes(render()).find((node) => node.props?.id === 'storage-limit-mb').props.value,
    settle,
    text: () => JSON.stringify(render()),
  };
}

for (const kind of ['storage', 'llm']) {
  test(`${kind}: saving while the initial read is pending does not write defaults`, async () => {
    const form = await card(kind);
    assert.equal(await form.save(), false);
    assert.deepEqual(form.submitted, []);
    await form.load(kind === 'storage'
      ? { max_total_size_mb: 512, total_physical_bytes: 1024 }
      : { base_url: 'https://example.test/v1', model: 'existing', search_timeout_secs: 45 });
    assert.equal(await form.save(), true);
    if (kind === 'storage') assert.deepEqual(form.submitted, [512]);
    else {
      assert.equal(form.submitted[0].search_timeout_secs, 45);
      assert.equal(form.submitted[0].model, 'existing');
    }
  });

  test(`${kind}: a failed initial read remains visible and cannot be saved`, async () => {
    const form = await card(kind);
    await form.fail();
    assert.equal(await form.save(), false);
    assert.deepEqual(form.submitted, []);
    assert.match(form.text(), /loadFailed/);
  });
}

test('storage: clearing the limit is invalid, but explicitly entering zero disables it', async () => {
  const form = await card('storage');
  await form.load({ max_total_size_mb: 512, total_physical_bytes: 1024 });
  for (const invalid of ['', ' ', '8', '-1', '9.5']) {
    form.input(invalid);
    assert.equal(await form.save(), false, `invalid limit: ${JSON.stringify(invalid)}`);
  }
  assert.deepEqual(form.submitted, []);
  form.input('0');
  assert.equal(await form.save(), true);
  form.input('9');
  assert.equal(await form.save(), true);
  assert.deepEqual(form.submitted, [0, 9]);
});

test('storage: a failed usage refresh does not undo a confirmed limit save', async () => {
  let unavailable = true;
  const form = await card('storage', {
    refreshStatus: async () => {
      if (unavailable) throw new Error('usage unavailable');
      return { total_physical_bytes: 2048 };
    },
  });
  await form.load({ max_total_size_mb: 512, total_physical_bytes: 1024 });
  assert.match(form.text(), /1\.00 KiB/, 'initial usage is visible');
  form.input('128');
  assert.equal(await form.save(), true, 'the configuration POST succeeded');
  assert.deepEqual(form.submitted, [128]);
  assert.match(form.text(), /128.0 MiB/, 'the confirmed limit remains visible');
  assert.match(form.text(), /usage unavailable/);
  assert.doesNotMatch(form.text(), /1\.00 KiB/, 'stale usage is not current usage');
  assert.match(form.text(), /—/, 'failed refresh displays unknown usage');
  unavailable = false;
  assert.equal(await form.save(), true);
  assert.doesNotMatch(form.text(), /usage unavailable/);
  assert.match(form.text(), /2\.00 KiB/, 'retry displays fresh usage');
});

test('storage: a rejected configuration write remains a failed save', async () => {
  let reads = 0;
  const form = await card('storage', {
    persistLimit: async () => { throw new Error('configuration read-only'); },
    refreshStatus: async () => { reads += 1; return { total_physical_bytes: 2048 }; },
  });
  await form.load({ max_total_size_mb: 512, total_physical_bytes: 1024 });
  form.input('128');
  assert.equal(await form.save(), false);
  assert.equal(reads, 0);
  assert.match(form.text(), /configuration read-only/);
});

test('settings: a completed write does not confirm an edit made while saving', async () => {
  let completeWrite;
  const write = new Promise((resolve) => { completeWrite = resolve; });
  const page = await card('page', { persistLimit: () => write });
  await page.load({ max_total_size_mb: 512, total_physical_bytes: 1024 });
  page.input('128');
  page.clickSave();
  assert.match(page.text(), /comp\.settings\.saving/);
  page.input('256');
  completeWrite();
  await page.settle();
  assert.deepEqual(page.submitted, [128]);
  assert.equal(page.value(), '256');
  assert.doesNotMatch(page.text(), /comp\.settings\.(saved|saving)/);
});

for (const edited of [false, true]) {
  test(`settings: failed write reports only the submitted revision (edited: ${edited})`, async () => {
    let failWrite;
    const write = new Promise((_, reject) => { failWrite = reject; });
    const page = await card('page', { persistLimit: () => write });
    await page.load({ max_total_size_mb: 512, total_physical_bytes: 1024 });
    page.input('128');
    page.clickSave();
    if (edited) page.input('256');
    failWrite(new Error('read-only'));
    await page.settle();
    assert.deepEqual(page.submitted, [128]);
    assert.equal(page.value(), edited ? '256' : '128');
    assert.equal(page.text().includes('comp.settings.saveFailed'), !edited);
    assert.doesNotMatch(page.text(), /comp\.settings\.saving/);
    assert.match(page.text(), /read-only/, 'keep the card-level error available');
  });
}

test('settings: a new edit clears a successful save message', async () => {
  const page = await card('page');
  await page.load({ max_total_size_mb: 512, total_physical_bytes: 1024 });
  page.input('128');
  page.clickSave();
  await page.settle();
  assert.match(page.text(), /comp\.settings\.saved/);
  page.input('300');
  assert.equal(page.value(), '300');
  assert.doesNotMatch(page.text(), /comp\.settings\.saved/);
});
