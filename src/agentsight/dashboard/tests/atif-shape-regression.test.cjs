const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { dirname, join } = require('node:path');
const { runInNewContext } = require('node:vm');
const test = require('node:test');

const step = (extra = {}) => ({ step_id: 1, source: 'agent', message: 'message', ...extra });
const document = (extra = {}) => ({ schema_version: 'ATIF-v1.7', session_id: 'fixture', steps: [step()], ...extra });

function collapsibles(page, root, title) {
  return page.find(root, (node) => node.type === 'button' && page.find(node, (child) =>
    child.type === 'span' &&
    child.props?.className === 'font-medium text-gray-700' &&
    child.props.children === title
  ).length > 0);
}

function viewer(locale = 'en-US') {
  const states = [], refs = [], readers = [], requests = [], downloads = [];
  let stateIndex = 0, refIndex = 0, child = false;
  const react = {
    useState(initial) {
      if (child) return [typeof initial === 'function' ? initial() : initial, () => {}];
      const index = stateIndex++;
      if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial;
      return [states[index], (value) => { states[index] = typeof value === 'function' ? value(states[index]) : value; }];
    },
    useRef(initial) { return refs[refIndex++] ??= { current: initial }; },
    useCallback: (callback) => callback,
    useMemo: (callback) => callback(),
    useEffect: () => {},
    createContext: () => ({}),
  };
  const output = dirname(process.env.AGENTSIGHT_ATIF_PAGE_BUILD);
  const tree = require(join(output, '../utils/trajectoryTree.js'));
  const roundModel = require(join(output, '../utils/roundModel.js'));
  let messages;
  const t = (key, params = {}) => Object.entries(params).reduce(
    (value, [name, replacement]) => value.replaceAll(`{${name}}`, String(replacement)),
    messages[locale][key],
  );
  const modules = {};
  function load(file, extra = '') {
    const exports = {};
    runInNewContext(readFileSync(file, 'utf8') + extra, {
      exports, URLSearchParams, Blob, AbortController, setTimeout: () => 0,
      URL: { createObjectURL(blob) { downloads.push(blob); return 'blob:private'; }, revokeObjectURL() {} },
      document: { createElement: () => ({ click() {}, remove() {} }), body: { appendChild() {} } },
      FileReader: class { constructor() { readers.push(this); } readAsText() {} },
      require(name) {
        if (name === 'react') return react;
        if (name === 'react/jsx-runtime') return { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) };
        if (name === 'react-router-dom') return { useSearchParams: () => [new URLSearchParams(), () => {}] };
        if (name === '../i18n') return { useI18n: () => ({ t }), useLocaleTag: () => locale };
        if (name === '../utils/trajectoryTree') return tree;
        if (name === '../utils/roundModel') return roundModel;
        if (name === '../utils/optimizationStrategies') return require(join(output, '../utils/optimizationStrategies.js'));
        if (name === '../utils/savings') return require(join(output, '../utils/savings.js'));
        if (name === '../utils/trajectoryTextFilter') return require(join(output, '../utils/trajectoryTextFilter.js'));
        if (name === '../utils/text') return require(join(output, '../utils/text.js'));
        if (name === '../utils/apiClient') return {
          fetchAtifBySession: (...args) => new Promise((resolve, reject) => requests.push({ kind: 'session', args, resolve, reject })),
          fetchTrajectoryAtif: (...args) => new Promise((resolve, reject) => requests.push({ kind: 'collected', args, resolve, reject })),
          fetchAtifByConversation: (...args) => new Promise((resolve, reject) => requests.push({ kind: 'conversation', args, resolve, reject })),
          fetchSessionSavings: async () => ({ items: [], total_compounded_saved: 0 }),
        };
        if (name === '../utils/wsCkpt') return { fetchWorkspaceSnapshots: async () => ({}), snapshotsMatchDocument: () => false };
        if (modules[name]) return modules[name];
        if (name === '../components/CausalAttributionPanel') return { CausalAttributionPanel: () => null };
        if (name === '../components/WorkspaceSnapshotDialog') return { WorkspaceSnapshotDialog: () => null };
        throw new Error(`Unexpected ATIF dependency ${name}`);
      },
    });
    return exports;
  }
  messages = load(join(output, '../i18n.js')).messages;
  modules['../utils/download'] = load(join(output, '../utils/download.js'));
  modules['../components/SubagentGraph'] = load(join(output, '../components/SubagentGraph.js'));
  const page = load(process.env.AGENTSIGHT_ATIF_PAGE_BUILD, '\nexports.parts = { isAtifDocument, StepCard };');
  function render() { stateIndex = 0; refIndex = 0; return page.AtifViewerPage(); }
  function nodes(node, predicate) {
    if (!node || typeof node !== 'object') return [];
    return [...(predicate(node) ? [node] : []), ...[node.props?.children].flat(Infinity).flatMap((value) => nodes(value, predicate))];
  }
  function renderChildren(node) {
    if (node == null || typeof node !== 'object') return node;
    if (Array.isArray(node)) return node.map(renderChildren);
    if (typeof node.type === 'function') return renderChildren(node.type(node.props));
    return { ...node, props: { ...node.props, children: renderChildren(node.props?.children) } };
  }
  return {
    requests, downloads, parts: page.parts, t,
    find(root, predicate) { return nodes(root, predicate); },
    messageText(value) {
      const card = page.parts.StepCard({ step: value, expandedSections: new Set(), onToggleSection() {} });
      return nodes(card, node => node.type?.name === 'ExpandableText')[0]?.props.text;
    },
    import(data) {
      const input = nodes(render(), (node) => node.type === 'input' && node.props.type === 'file')[0];
      input.props.onChange({ target: { files: [{ name: 'fixture.json' }], value: 'fixture.json' } });
      readers.at(-1).onload({ target: { result: JSON.stringify(data) } });
    },
    load(kind = 'session') {
      if (kind === 'conversation') nodes(render(), (node) => node.type === 'button' && node.props.children === t('atif.byConversation'))[0].props.onClick();
      nodes(render(), (node) => node.type === 'input' && node.props.type === 'text')[0].props.onChange({ target: { value: 'fixture' } });
      nodes(render(), (node) => node.type === 'button' && node.props.children === t('atif.load'))[0].props.onClick();
    },
    search(value) {
      nodes(render(), (node) => node.type === 'input' && node.props.type === 'search')[0].props.onChange({ target: { value } });
    },
    error() { return nodes(render(), (node) => node.props?.className === 'bg-red-50 border border-red-200 rounded-xl p-4 text-red-600 text-sm')[0]?.props.children.at(-1); },
    session() { return nodes(render(), (node) => node.type === 'span' && node.props.className === 'text-xs text-gray-400 font-mono truncate')[0]?.props.children; },
    renderAll() { const element = render(); child = true; try { return renderChildren(element); } finally { child = false; } },
    renderStep(value) {
      child = true;
      try { return renderChildren(page.parts.StepCard({ step: value, expandedSections: new Set(['1-toolcalls', '1-observation', '1-reasoning']), onToggleSection() {} })); }
      finally { child = false; }
    },
    download() { nodes(render(), (node) => node.type === 'button' && node.props.children === t('atif.downloadJson'))[0].props.onClick(); },
  };
}

const malformed = [
  null, [], { schema_version: 7 },
  document({ steps: [null] }), document({ steps: {} }),
  document({ session_id: 7 }), document({ trajectory_id: {} }), document({ notes: [] }),
  document({ agent: { name: 7, version: '1' } }),
  document({ agent: { name: 'agent', version: {} } }),
  document({ agent: { name: 'agent', version: '1', model_name: [] } }),
  document({ agent: { name: 'agent', version: '1', tool_definitions: {} } }),
  document({ steps: [step({ step_id: '1' })] }), document({ steps: [step({ source: {} })] }),
  document({ steps: [step({ message: {} })] }), document({ steps: [step({ reasoning_content: [] })] }),
  document({ steps: [step({ timestamp: {} })] }), document({ steps: [step({ model_name: [] })] }),
  document({ steps: [step({ tool_calls: [null] })] }), document({ steps: [step({ tool_calls: {} })] }),
  document({ steps: [step({ tool_calls: [{ tool_call_id: 1, function_name: 'tool' }] })] }),
  document({ steps: [step({ tool_calls: [{ tool_call_id: 'call', function_name: {} }] })] }),
  document({ steps: [step({ observation: [] })] }),
  document({ steps: [step({ observation: { results: [null] } })] }),
  document({ steps: [step({ observation: { results: {} } })] }),
  document({ steps: [step({ observation: { results: [{ source_call_id: [] }] } })] }),
  document({ steps: [step({ observation: { results: [{ subagent_trajectory_ref: [null] }] } })] }),
  document({ steps: [step({ observation: { results: [{ subagent_trajectory_ref: [{ trajectory_id: [] }] }] } })] }),
  document({ steps: [step({ metrics: { prompt_tokens: '3' } })] }),
  document({ final_metrics: { total_steps: {} } }), document({ final_metrics: [] }),
  document({ subagent_trajectories: [document({ steps: [null] })] }), document({ subagent_trajectories: [null] }),
  ...[
    [null], [{}], [{ type: 'text', text: 3 }],
    [{ type: 'image', source: null }],
    [{ type: 'image', source: { media_type: 'image/png', path: 3 } }],
    [{ type: 'image', source: { media_type: 'text/plain', path: 'image.txt' } }],
    [{ type: 'image', source: { media_type: ['image/png'], path: 'image.png' } }],
    [{ type: 'text', text: 'text', source: { media_type: 'image/png', path: 'image.png' } }],
    [{ type: 'image', text: 'unexpected text', source: { media_type: 'image/png', path: 'image.png' } }],
    [{ type: 'unknown' }],
  ].map(message => document({ steps: [step({ message })] })),
];

const contentParts = [
  { type: 'text', text: 'What color is the square?' },
  { type: 'image', source: { media_type: 'image/png', path: 'images/square.png' } },
];

test('ATIF v1.6/v1.7 text and image message parts render and export unchanged', async () => {
  const messages = [contentParts, [contentParts[0]], [], ...['image/jpeg', 'image/png', 'image/gif', 'image/webp'].map(media_type => [
    { type: 'image', source: { media_type, path: 'images/fixture' } },
  ])];
  const cases = ['ATIF-v1.6', 'ATIF-v1.7'].flatMap(schema_version => messages.map(message => ({ schema_version, message })));
  for (const { schema_version, message } of cases) {
    const data = document({
      schema_version,
      agent: { name: 'fixture-agent', version: '1' },
      steps: [step({ source: 'user', message })],
      subagent_trajectories: [document({ trajectory_id: 'child', steps: [step({ message })] })],
    });
    const page = viewer();
    assert.equal(page.parts.isAtifDocument(data), true);
    page.import(data);
    assert.equal(page.error(), undefined);
    assert.equal(page.session(), 'fixture');
    const rendered = JSON.stringify(page.renderAll());
    if (message.length > 0) assert.ok(rendered.includes(message[0].text ?? message[0].source.path));
    const display = page.messageText(data.steps[0]);
    for (const part of message) assert.ok(display.includes(part.text ?? part.source.path));
    if (message.length === 0) assert.equal(display, undefined);
    const { roundMatchesText } = require(join(dirname(process.env.AGENTSIGHT_ATIF_PAGE_BUILD), '../utils/trajectoryTextFilter.js'));
    for (const part of message) {
      assert.equal(roundMatchesText(data.steps, part.text ?? part.source.path), true);
    }
    page.download();
    assert.deepEqual(JSON.parse(await page.downloads[0].text()), data);
  }
});

test('valid content-part conversation and session responses remain viewable', async () => {
  for (const kind of ['conversation', 'session']) {
    const data = document({ steps: [step({ source: 'user', message: contentParts })] });
    const page = viewer();
    page.load(kind);
    page.requests[0].resolve(data);
    await new Promise(setImmediate);
    assert.equal(page.session(), 'fixture');
    assert.equal(page.error(), undefined);
    assert.doesNotThrow(() => page.renderAll());
  }
});

for (const [index, data] of malformed.entries()) {
  test(`consumed malformed shape ${index} cannot replace a valid import`, () => {
    const page = viewer();
    page.import(document({ session_id: 'kept' }));
    page.import(data);
    assert.equal(page.session(), 'kept', `malformed fixture ${index} replaced the document`);
    assert.ok(page.error(), `malformed fixture ${index} did not report an error`);
  });
}

test('optional nullable fields and arbitrary JSON payloads remain supported and export unchanged', async () => {
  const data = document({ agent: null, notes: null, trajectory_id: null, final_metrics: null, extra: [1, 'extension'], steps: [step({
    timestamp: null, model_name: null, reasoning_content: null, metrics: null,
    tool_calls: [{ tool_call_id: 'call', function_name: 'tool', arguments: [null, false, { nested: 'value' }] }],
    observation: { results: [{ source_call_id: null, content: { output: [1, null] }, subagent_trajectory_ref: null }] },
  })], subagent_trajectories: null });
  const page = viewer();
  page.import(data);
  assert.equal(page.session(), 'fixture');
  assert.equal(page.error(), undefined);
  assert.doesNotThrow(() => page.renderStep(data.steps[0]));
  page.download();
  assert.deepEqual(JSON.parse(await page.downloads[0].text()), data);
  for (const value of [document({ steps: null }), document({ agent: { name: 'agent' } }), { schema_version: 'ATIF-v1.7' }]) assert.equal(page.parts.isAtifDocument(value), true);
});

test('omitted default tool arguments render through the real step and tool components', () => {
  const page = viewer();
  const value = step({ tool_calls: [{ tool_call_id: 'call', function_name: 'tool' }] });
  page.import(document({ steps: [value] }));
  assert.equal(page.session(), 'fixture');
  assert.doesNotThrow(() => page.renderStep(value));
});

test('an imported user observation remains searchable and expands through the real section control', () => {
  const page = viewer();
  const content = { output: 'user-observation-needle' };
  page.import(document({ steps: [
    step({
      source: 'user',
      message: 'mixed user input',
      observation: { results: [{ source_call_id: 'call-user', content }] },
    }),
    step({ step_id: 2, source: 'user', message: 'unrelated round' }),
  ] }));

  page.search('user-observation-needle');
  let rendered = page.renderAll();
  assert.ok(JSON.stringify(rendered).includes(page.t('atif.activeRoundMatch', { index: 1, matched: 1, total: 2 })));

  const title = page.t('atif.observation');
  let buttons = collapsibles(page, rendered, title);
  assert.equal(buttons.length, 1);
  assert.equal(page.find(buttons[0], (node) => node.props?.className?.includes('bg-gray-200') && node.props.children === 1).length, 1);

  const expected = JSON.stringify(content, null, 2);
  const contents = (root) => page.find(root, (node) => node.type === 'pre' && node.props.children === expected);
  assert.equal(contents(rendered).length, 0, 'the observation starts collapsed');

  buttons[0].props.onClick();
  rendered = page.renderAll();
  assert.equal(contents(rendered).length, 1);
  assert.ok(JSON.stringify(rendered).includes(page.t('atif.callLabel', { id: 'call-user' })));

  collapsibles(page, rendered, title)[0].props.onClick();
  rendered = page.renderAll();
  assert.equal(contents(rendered).length, 0, 'the same control collapses the observation again');
});

test('observation rendering is source-independent without exposing agent-only sections', () => {
  const page = viewer();
  const value = step({
    reasoning_content: 'agent reasoning',
    tool_calls: [{ tool_call_id: 'call-agent', function_name: 'agent-tool' }],
    observation: { results: [{ content: 'captured result' }] },
    metrics: { prompt_tokens: 3 },
  });
  const user = page.renderStep(step({ ...value, source: 'user' }));
  assert.equal(collapsibles(page, user, page.t('atif.observation')).length, 1);
  assert.equal(collapsibles(page, user, page.t('atif.reasoning')).length, 0);
  assert.equal(collapsibles(page, user, page.t('atif.toolCall')).length, 0);
  assert.ok(!JSON.stringify(user).includes('agent-tool'));
  assert.ok(!JSON.stringify(user).includes(page.t('atif.inputLabel', { n: '3' })));

  const agent = page.renderStep(value);
  assert.equal(collapsibles(page, agent, page.t('atif.observation')).length, 1);
  const text = JSON.stringify(agent);
  const ordered = [
    page.t('atif.reasoning'),
    page.t('atif.toolCall'),
    page.t('atif.observation'),
    page.t('atif.inputLabel', { n: '3' }),
  ].map((label) => text.indexOf(label));
  assert.ok(ordered.every((index) => index >= 0));
  assert.deepEqual(ordered, [...ordered].sort((a, b) => a - b));
});

test('cached-only step metrics remain visible in the step card', () => {
  const page = viewer();
  for (const metrics of [
    { cached_tokens: 123 },
    { prompt_tokens: null, completion_tokens: null, cached_tokens: 123 },
  ]) {
    const value = step({ metrics });
    const data = document({ steps: [value] });
    assert.equal(page.parts.isAtifDocument(data), true, 'the partial metrics are valid ATIF');
    page.import(data);
    assert.equal(page.error(), undefined);
    assert.ok(JSON.stringify(page.renderStep(value)).includes(page.t('atif.cacheLabel', { n: '123' })),
      'cached-only metrics should render a cache badge');
  }
});

test('cache badge keeps mixed metrics and omits zero or absent cache-only rows', () => {
  const page = viewer();
  for (const metrics of [undefined, {}, { cached_tokens: null }, { cached_tokens: 0 }]) {
    const rendered = JSON.stringify(page.renderStep(step({ metrics })));
    assert.ok(!rendered.includes('bg-yellow-50'), 'unknown or zero cache does not show a badge');
    assert.ok(!rendered.includes('border-t border-gray-100'), 'empty metrics do not add a separator');
  }
  const rendered = JSON.stringify(page.renderStep(step({ metrics: {
    prompt_tokens: 0, completion_tokens: 5, cached_tokens: 123,
  } })));
  assert.ok(rendered.includes(page.t('atif.inputLabel', { n: '0' })));
  assert.ok(rendered.includes(page.t('atif.outputLabel', { n: '5' })));
  assert.ok(rendered.includes(page.t('atif.cacheLabel', { n: '123' })));
});

test('malformed conversation responses become localized load errors', async () => {
  for (const locale of ['en-US', 'zh-CN']) {
    const page = viewer(locale);
    page.load('conversation');
    page.requests[0].resolve(document({ steps: [null] }));
    await new Promise(setImmediate);
    assert.equal(page.session(), undefined);
    assert.equal(page.error(), page.t('atif.malformedDocument'));
    assert.doesNotThrow(() => page.renderAll());
  }
});

test('a malformed export falls back to a valid collected document and validates the fallback', async () => {
  for (const valid of [true, false]) {
    const page = viewer();
    page.load();
    page.requests[0].resolve(document({ steps: [null] }));
    await new Promise(setImmediate);
    assert.equal(page.requests[1]?.kind, 'collected');
    page.requests[1].resolve(valid ? document() : document({ steps: [step({ message: {} })] }));
    await new Promise(setImmediate);
    assert.equal(page.session(), valid ? 'fixture' : undefined);
    assert.equal(page.error(), valid ? undefined : page.t('atif.malformedCollected', { id: 'fixture' }));
  }
});

test('embedded document identities survive validation and render in the actual graph', () => {
  const data = document({ subagent_trajectories: [document({ session_id: 'child', trajectory_id: 'child/id', agent: { name: 'agentsight-opt:child', version: '1' }, steps: [] })] });
  const page = viewer();
  assert.equal(page.parts.isAtifDocument(data), true);
  page.import(data);
  assert.doesNotThrow(() => page.renderAll());
  assert.ok(JSON.stringify(page.renderAll()).includes('child'), 'the actual graph renders the embedded child');
  assert.equal(data.subagent_trajectories[0].trajectory_id, 'child/id');
});

const { buildTrajectoryTree, decodeNodePath, encodeNodePath, findNodeByPath, findNodeByRef, layoutTree, NODE_H } = require(process.env.AGENTSIGHT_TRAJECTORY_TREE_BUILD);

test('an explicit subagent trajectory wins over a shared run session', () => {
  const data = document({
    trajectory_id: 'parent', session_id: 'shared-run',
    subagent_trajectories: [document({ trajectory_id: 'child', session_id: 'shared-run' })],
  });
  const original = JSON.stringify(data);
  const tree = buildTrajectoryTree(data);
  assert.equal(findNodeByRef(tree, { trajectory_id: 'child', session_id: 'shared-run' }).doc.trajectory_id, 'child');
  assert.equal(JSON.stringify(data), original);
});

test('missing explicit trajectories do not fall back to another document session', () => {
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent', session_id: 'shared-run',
    subagent_trajectories: [document({ trajectory_id: 'child', session_id: 'shared-run' })],
  }));
  assert.equal(findNodeByRef(tree, { trajectory_id: 'missing', session_id: 'shared-run' }), null);
});

test('legacy session-only references and nested explicit references still resolve', () => {
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent', session_id: 'run',
    subagent_trajectories: [document({
      trajectory_id: 'child', session_id: 'child-run',
      subagent_trajectories: [document({ trajectory_id: 'nested', session_id: 'child-run' })],
    })],
  }));
  assert.equal(findNodeByRef(tree, { session_id: 'run' }).doc.trajectory_id, 'parent');
  assert.equal(findNodeByRef(tree, { trajectory_id: '', session_id: 'child-run' }).doc.trajectory_id, 'child');
  assert.equal(findNodeByRef(tree, { trajectory_id: 'nested', session_id: 'child-run' }).doc.trajectory_id, 'nested');
});

test('an embedded subagent with an empty id keeps its own key and row', () => {
  // `findNodeByRef` already reads an empty trajectory id as absent
  // (`ref.trajectory_id || ref.session_id`), so identity has to agree: the
  // empty id otherwise becomes the node key "", the same key the root carries
  // (`encodeNodePath([])`), which collapses the centre map and draws the edge
  // to that child at the root's row.
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent', session_id: 'run',
    subagent_trajectories: [
      document({ trajectory_id: '', session_id: '', steps: [] }),
      document({ trajectory_id: 'b', session_id: 'run-b' }),
    ],
  }));
  assert.notEqual(tree.children[0].key, tree.key, 'the child must not reuse the root key');

  const layout = layoutTree(tree);
  const keys = layout.nodes.map((n) => n.node.key);
  assert.equal(new Set(keys).size, keys.length, `duplicate node keys: ${JSON.stringify(keys)}`);

  const centres = new Map(layout.nodes.map((n) => [n.node.key, n.y + NODE_H / 2]));
  for (const edge of layout.edges) {
    assert.equal(
      edge.y2,
      centres.get(edge.toKey),
      `edge ${JSON.stringify(edge.fromKey)}->${JSON.stringify(edge.toKey)} leaves the target row`,
    );
  }
});

test('external subagent ref with empty trajectory_id is preserved instead of silently dropped', () => {
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent',
    session_id: 'parent-run',
    steps: [{
      step_id: 1,
      source: 'agent',
      message: 'spawned subagent',
      observation: {
        results: [{
          subagent_trajectory_ref: [{ trajectory_id: '', session_id: 'ext-session-1' }],
        }],
      },
    }],
  }));
  assert.ok(tree, 'tree must not be null when an external subagent ref has empty trajectory_id');
  assert.equal(tree.children.length, 1);
  assert.equal(tree.children[0].externalSessionId, 'ext-session-1');
  const found = findNodeByRef(tree, { trajectory_id: '', session_id: 'ext-session-1' });
  assert.ok(found, 'findNodeByRef must resolve external subagent ref with empty trajectory_id');
  assert.equal(found.externalSessionId, 'ext-session-1');
});

test('external subagent ref with explicit trajectory_id resolves via findNodeByRef', () => {
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent',
    session_id: 'parent-run',
    steps: [{
      step_id: 1,
      source: 'agent',
      message: 'spawned two external trajectories in one session',
      observation: {
        results: [{
          subagent_trajectory_ref: [
            { trajectory_id: 'ext-traj-1', session_id: 'ext-session-2' },
            { trajectory_id: 'ext-traj-2', session_id: 'ext-session-2' },
          ],
        }],
      },
    }],
  }));
  assert.ok(tree);
  assert.equal(tree.children.length, 1, 'same external session must stay deduplicated to one node');
  const found1 = findNodeByRef(tree, { trajectory_id: 'ext-traj-1', session_id: 'ext-session-2' });
  const found2 = findNodeByRef(tree, { trajectory_id: 'ext-traj-2', session_id: 'ext-session-2' });
  assert.ok(found1, 'first external trajectory_id must resolve to its external node');
  assert.ok(found2, 'second external trajectory_id on the same session must also resolve');
  assert.equal(found1.externalSessionId, 'ext-session-2');
  assert.equal(found2.externalSessionId, 'ext-session-2');
  assert.equal(
    findNodeByRef(tree, { trajectory_id: 'unknown-traj', session_id: 'ext-session-2' }),
    null,
    'unreferenced trajectory_id must not falsely match an external node',
  );
});

test('sibling embedded subagents sharing a run session_id keep distinct keys, edges, and paths', () => {
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent',
    session_id: 'shared-run',
    subagent_trajectories: [
      document({ session_id: 'shared-run', agent: { name: 'researcher', version: '1' } }),
      document({ session_id: 'shared-run', agent: { name: 'reviewer', version: '1' } }),
      document({ trajectory_id: '#3', session_id: 'explicit-hash' }),
      document({ trajectory_id: '', session_id: '' }),
    ],
  }));

  const layout = layoutTree(tree);
  const keys = layout.nodes.map((n) => n.node.key);
  assert.equal(new Set(keys).size, keys.length, `duplicate node keys: ${JSON.stringify(keys)}`);

  const centres = new Map(layout.nodes.map((n) => [n.node.key, n.y + NODE_H / 2]));
  for (const edge of layout.edges) {
    assert.equal(
      edge.y2,
      centres.get(edge.toKey),
      `edge ${JSON.stringify(edge.fromKey)}->${JSON.stringify(edge.toKey)} leaves the target row`,
    );
  }

  // Every sibling must survive URL encode/decode round-trip and resolve back to itself.
  for (const child of tree.children) {
    const roundTripped = decodeNodePath(encodeNodePath(child.path));
    assert.equal(findNodeByPath(tree, roundTripped), child, `child ${child.label} must be uniquely selectable`);
  }
});

test('external subagent nodes whose fallback refId collides with a sibling still get unique keys', () => {
  const tree = buildTrajectoryTree(document({
    trajectory_id: 'parent',
    session_id: 'parent-run',
    subagent_trajectories: [
      document({ trajectory_id: 'ext-a', session_id: 'embedded-1' }),
      document({ trajectory_id: 'ext-b', session_id: 'embedded-2' }),
    ],
    steps: [{
      step_id: 1,
      source: 'agent',
      message: 'spawned external refs with colliding fallback ids',
      observation: {
        results: [{
          subagent_trajectory_ref: [
            { trajectory_id: 'shared-ext-traj', session_id: 'ext-a' },
            { trajectory_id: 'shared-ext-traj', session_id: 'ext-b' },
          ],
        }],
      },
    }],
  }));

  const layout = layoutTree(tree);
  const keys = layout.nodes.map((n) => n.node.key);
  assert.equal(new Set(keys).size, keys.length, `duplicate node keys: ${JSON.stringify(keys)}`);
  for (const child of tree.children) {
    assert.equal(findNodeByPath(tree, decodeNodePath(encodeNodePath(child.path))), child);
  }
});

test('embedded trajectory IDs, session IDs and graph keys have distinct namespaces', () => {
  const refs = [
    { trajectory_id: 'run-a', session_id: 'run-b' },
    { session_id: 'worker' },
    { trajectory_id: '#1', session_id: 'other' },
    { trajectory_id: 'worker', session_id: 'run-a' },
    { session_id: 'run-a' },
  ];
  const tree = buildTrajectoryTree(document({
    subagent_trajectories: [
      document({ trajectory_id: 'worker', session_id: 'run-a' }),
      document({ trajectory_id: '', session_id: '' }),
    ],
    steps: [step({ observation: { results: [{ subagent_trajectory_ref: refs }] } })],
  }));
  assert.deepEqual(tree.children.filter(c => !c.doc).map(c => c.externalSessionId),
    ['run-b', 'worker', 'other']);
});
