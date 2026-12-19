const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { runInNewContext } = require('node:vm');
const test = require('node:test');

const model = {};
runInNewContext(readFileSync(process.env.AGENTSIGHT_SESSION_MODEL_BUILD, 'utf8'), {
  exports: model, require: () => ({}),
});
const merge = (ebpf, logs) => JSON.parse(JSON.stringify(model.mergeSessions(ebpf, logs)));
const captured = (id, extra = {}) => ({
  session_id: id, agent_name: 'capture', model: 'ebpf-model', conversation_count: 3,
  total_input_tokens: 20, total_output_tokens: 10, first_user_query: 'capture first',
  last_user_query: 'capture last', last_seen_ns: 1_000_000, ...extra,
});
const logged = (id, extra = {}) => ({
  session_id: id, agent_name: 'log-agent', model_name: 'log-model', project: '/project',
  num_steps: 7, total_prompt_tokens: 40, total_completion_tokens: 30,
  collected_at_ns: 2_000_000, first_user_message: 'log first', last_user_message: 'log last',
  is_subagent: false, ...extra,
});

test('pure model preserves source precedence and does not mutate frozen input', () => {
  const ebpf = Object.freeze([Object.freeze(captured('same'))]);
  const logs = Object.freeze([Object.freeze(logged('same'))]);
  assert.deepEqual(merge(ebpf, logs), [{
    session_id: 'same', sources: ['ebpf', 'log'], agent_name: 'capture', project: '/project',
    model: 'ebpf-model', count: 3, input_tokens: 20, output_tokens: 10,
    first_message: 'log first', last_message: 'log last', last_active_ms: 2, subagent_count: 0,
  }]);
  assert.equal(ebpf[0].model, 'ebpf-model');
  assert.equal(logs[0].session_id, 'same');
});

test('Codex rollout UUID aliases retain the captured row identity', () => {
  const id = '00000000-0000-0000-0000-000000000001';
  const result = merge([captured(id)], [logged(`rollout-2026-10-01-${id}`)]);
  assert.equal(result.length, 1);
  assert.equal(result[0].session_id, id);
  assert.deepEqual(result[0].sources, ['ebpf', 'log']);
});

test('an older collected trajectory cannot replace a newer live prompt preview', () => {
  const liveMs = Date.parse('2026-11-28T12:05:00Z');
  const id = '00000000-0000-0000-0000-000000000117';
  for (const logId of [id, `rollout-2026-11-28T12-00-00-${id}`]) {
    const [row] = merge([captured(id, { last_seen_ns: liveMs * 1_000_000 })], [
      logged(logId, { end_time: '2026-11-28T12:00:00Z', collected_at_ns: (liveMs + 60_000) * 1_000_000 }),
    ]);
    assert.equal(row.last_message, 'capture last', logId);
    assert.equal(row.first_message, 'log first', logId);
  }
});

test('the collected tail stays preferred when newer, tied, or actual activity is uncertain', () => {
  const liveMs = Date.parse('2026-11-28T12:05:00Z');
  const live = captured('session', { last_seen_ns: liveMs * 1_000_000 });
  for (const end of ['2026-11-28T12:05:00Z', '2026-11-28T12:06:00Z', undefined, 'invalid']) {
    const [row] = merge([live], [logged('session', { end_time: end })]);
    assert.equal(row.last_message, 'log last', String(end));
  }
  const older = logged('session', { end_time: '2026-11-28T12:00:00Z' });
  assert.equal(merge([{ ...live, last_seen_ns: 0 }], [older])[0].last_message, 'log last');
  assert.equal(merge([{ ...live, last_user_query: ' ' }], [older])[0].last_message, 'log last');
});

test('an older alias cannot replace a newer collected preview after merging into the live row', () => {
  const id = '00000000-0000-0000-0000-000000000118';
  const live = captured(id, { last_seen_ns: Date.parse('2026-11-28T12:00:00Z') * 1_000_000 });
  const newest = logged(id, { end_time: '2026-11-28T12:06:00Z', last_user_message: 'newer collected' });
  const older = logged(`rollout-2026-11-28T12-01-00-${id}`, { end_time: '2026-11-28T12:01:00Z' });
  for (const snapshots of [[newest, older], [older, newest]]) {
    assert.equal(merge([live], snapshots)[0].last_message, 'newer collected');
  }
});

test('Codex rollout alias carries subagent counts to the captured bare UUID', () => {
  const id = '00000000-0000-0000-0000-000000000002';
  const stem = `rollout-2026-10-01-${id}`;
  const result = merge([captured(id)], [
    logged(stem),
    logged(`${stem}:subagent:child`, { is_subagent: true }),
  ]);
  assert.equal(result.length, 1, 'the parent must merge into the captured row');
  assert.equal(result[0].session_id, id);
  assert.deepEqual(result[0].sources, ['ebpf', 'log']);
  assert.equal(result[0].subagent_count, 1, 'the badge count must reach the merged row');
});

test('log parents hide children regardless of arrival order and orphan children remain', () => {
  const child = logged('parent:subagent:child', { is_subagent: true });
  for (const logs of [[child, logged('parent')], [logged('parent'), child]]) {
    const result = merge([], logs);
    assert.equal(result.length, 1);
    assert.equal(result[0].session_id, 'parent');
    assert.equal(result[0].subagent_count, 1);
  }
  assert.equal(merge([], [child])[0].session_id, child.session_id);
  assert.equal(merge([captured('parent')], [child]).length, 1);
});

test('explicit collected parent IDs fold Hermes children into the parent', () => {
  const parent = logged('hermes:parent', { source: 'hermes' });
  const child = logged('hermes:child', {
    source: 'hermes',
    is_subagent: true,
    parent_session_id: parent.session_id,
  });
  for (const logs of [[child, parent], [parent, child]]) {
    const result = merge([], logs);
    assert.equal(result.length, 1);
    assert.equal(result[0].session_id, parent.session_id);
    assert.equal(result[0].subagent_count, 1);
  }

  const orphan = merge([], [child]);
  assert.equal(orphan.length, 1, 'a Hermes child without its parent stays reachable');
  assert.equal(orphan[0].session_id, child.session_id);
});

test('a captured child is folded only when its collected parent is present', () => {
  const parent = logged('hermes:parent', { source: 'hermes' });
  const child = logged('hermes:child', {
    source: 'hermes', is_subagent: true, parent_session_id: parent.session_id,
  });
  const capturedChild = captured(child.session_id);
  const captures = [captured(parent.session_id), capturedChild];
  for (const logs of [[parent, child], [child, parent]]) {
    const result = merge(captures, logs);
    assert.deepEqual(result.map((row) => row.session_id), [parent.session_id]);
    assert.deepEqual(result[0].sources, ['ebpf', 'log']);
    assert.equal(result[0].subagent_count, 1);
  }

  const orphan = merge([capturedChild], [child]);
  assert.deepEqual(orphan.map((row) => row.session_id), [child.session_id]);
  assert.deepEqual(orphan[0].sources, ['ebpf', 'log']);

  const captureOnly = merge(captures, [parent]);
  const visibleChild = captureOnly.find((row) => row.session_id === child.session_id);
  assert.equal(captureOnly.length, 2);
  assert.deepEqual(visibleChild.sources, ['ebpf']);
});

test('a capture stays selectable when its direct parent is folded', () => {
  const a = logged('A', { source: 'hermes' });
  const b = logged('B', { source: 'hermes', is_subagent: true, parent_session_id: 'A' });
  const c = logged('C', { source: 'hermes', is_subagent: true, parent_session_id: 'B' });
  const captures = [captured('C')];
  for (const logs of [[a, b, c], [c, b, a]]) {
    const rows = merge(captures, logs);
    assert.deepEqual(new Set(rows.map((row) => row.session_id)), new Set(['A', 'C']));
    assert.equal(rows.find((row) => row.session_id === 'A').subagent_count, 1);
    assert.deepEqual(rows.find((row) => row.session_id === 'C').sources, ['ebpf']);
  }

  const withoutRoot = merge(captures, [b, c]);
  assert.deepEqual(withoutRoot.map((row) => row.session_id), ['B']);
  assert.equal(withoutRoot[0].subagent_count, 1);
  const orphan = merge(captures, [a, c]).find((row) => row.session_id === 'C');
  assert.deepEqual(orphan.sources, ['ebpf', 'log']);
});

test('last activity precedence, invalid timestamp fallback and stable ties are unchanged', () => {
  const result = merge([captured('older'), captured('tie')], [
    logged('fallback', { end_time: 'invalid', collected_at_ns: 4_000_000 }),
    logged('dated', { end_time: '2026-01-01T00:00:00Z' }),
    logged('unknown', { collected_at_ns: 0 }),
    logged('older', { collected_at_ns: 0 }),
  ]);
  assert.deepEqual(result.map((row) => row.session_id), ['dated', 'fallback', 'older', 'tie', 'unknown']);
  assert.equal(result[2].last_active_ms, 1);
  assert.equal(result[4].last_active_ms, null);
});

test('missing captured display values fall back to logs while nullable previews keep capture', () => {
  const result = merge([captured('same', { agent_name: '', model: null })], [logged('same', {
    first_user_message: null, last_user_message: null,
  })]);
  assert.equal(result[0].agent_name, 'log-agent');
  assert.equal(result[0].model, 'log-model');
  assert.equal(result[0].first_message, 'capture first');
  assert.equal(result[0].last_message, 'capture last');
  assert.deepEqual(merge(null, null), []);
});

test('parent lookup reads a large orphan window linearly', () => {
  const length = 200;
  let rowReads = 0;
  const logs = new Proxy(Array.from({ length }, (_, i) => logged(`missing-${i}:subagent:c`, {
    is_subagent: true,
  })), {
    get(target, key, receiver) {
      if (typeof key === 'string' && /^\d+$/.test(key)) rowReads += 1;
      return Reflect.get(target, key, receiver);
    },
  });
  assert.equal(merge([], logs).length, length);
  assert.ok(rowReads <= length * 6, `read ${rowReads} rows for ${length} inputs`);
});

test('an eBPF-only parent hides and counts its aliased log-side children', () => {
  // A Codex parent captured only by eBPF is keyed by the bare trailing UUID
  // while its log-collected children carry the full rollout stem in their
  // composite ids. The parent IS present, so the children must fold into it
  // (no stray orphan rows) and its badge must show their count.
  const uuid = '00000000-0000-0000-0000-000000000123';
  const stem = `rollout-2026-10-02T09-30-00-${uuid}`;
  const children = [
    logged(`${stem}:subagent:c1`, { is_subagent: true }),
    logged(`${stem}:subagent:c2`, { is_subagent: true }),
  ];
  const result = merge([captured(uuid)], children);
  assert.equal(result.length, 1, 'both children must fold into the aliased parent');
  assert.equal(result[0].session_id, uuid);
  assert.deepEqual(result[0].sources, ['ebpf']);
  assert.equal(result[0].subagent_count, 2, 'the eBPF-only parent shows its child count');
});

test('an aliased parent present in both sources counts its children once', () => {
  // Both sources hold the parent (eBPF bare UUID, log rollout stem) plus one
  // child: the alias tallies and the merged-branch carry-over must agree, not
  // double-count.
  const uuid = '00000000-0000-0000-0000-000000000456';
  const stem = `rollout-2026-10-03T11-00-00-${uuid}`;
  const result = merge([captured(uuid)], [
    logged(stem),
    logged(`${stem}:subagent:c1`, { is_subagent: true }),
  ]);
  assert.equal(result.length, 1);
  assert.deepEqual(result[0].sources, ['ebpf', 'log']);
  assert.equal(result[0].subagent_count, 1);
});

test('an aliased orphan child without any parent row stays visible', () => {
  // The alias resolution must not swallow genuine orphans: no parent row in
  // either source means the child stays reachable as its own row.
  const uuid = '00000000-0000-0000-0000-000000000789';
  const stem = `rollout-2026-10-04T12-00-00-${uuid}`;
  const child = logged(`${stem}:subagent:c1`, { is_subagent: true });
  const result = merge([], [child]);
  assert.equal(result.length, 1);
  assert.equal(result[0].session_id, child.session_id);
});

test('ambiguous Codex rollout parents are not combined into the captured UUID row', () => {
  const uuid = '00000000-0000-0000-0000-000000000abc';
  const first = `rollout-2026-10-05T09-00-00-${uuid}`;
  const second = `rollout-2026-10-05T10-00-00-${uuid}`;

  const withParents = merge([captured(uuid)], [
    logged(first, { source: 'codex', first_user_message: 'first rollout', collected_at_ns: 3_000_000 }),
    logged(`${first}:subagent:c1`, { source: 'codex', is_subagent: true }),
    logged(second, { source: 'codex', first_user_message: 'second rollout', collected_at_ns: 4_000_000 }),
    logged(`${second}:subagent:c2`, { source: 'codex', is_subagent: true }),
  ]);
  const byId = new Map(withParents.map((row) => [row.session_id, row]));
  assert.equal(withParents.length, 3, 'captured UUID and both rollout parents stay distinct');
  assert.deepEqual(byId.get(uuid).sources, ['ebpf']);
  assert.equal(byId.get(uuid).subagent_count, 0);
  assert.equal(byId.get(uuid).first_message, 'capture first');
  assert.equal(byId.get(first).subagent_count, 1);
  assert.equal(byId.get(first).first_message, 'first rollout');
  assert.equal(byId.get(second).subagent_count, 1);
  assert.equal(byId.get(second).first_message, 'second rollout');

  const withoutParents = merge([captured(uuid), captured(`${first}:subagent:c1`)], [
    logged(`${first}:subagent:c1`, { source: 'codex', is_subagent: true }),
    logged(`${second}:subagent:c2`, { source: 'codex', is_subagent: true }),
  ]);
  assert.equal(withoutParents.length, 3, 'parentless ambiguous rollout children remain reachable');
  const withoutById = new Map(withoutParents.map((row) => [row.session_id, row]));
  assert.equal(withoutById.get(uuid).subagent_count, 0);
  assert.ok(withoutById.has(`${first}:subagent:c1`));
  assert.ok(withoutById.has(`${second}:subagent:c2`));
  assert.deepEqual(withoutById.get(`${first}:subagent:c1`).sources, ['ebpf', 'log']);
});

test('non-Codex rollout-prefixed trajectories do not alias or block a unique Codex rollout', () => {
  const uuid = '00000000-0000-0000-0000-000000000def';
  const other = `rollout-other-${uuid}`;
  const codexStem = `rollout-2026-10-06T08-00-00-${uuid}`;

  const qoderOnly = merge([captured(uuid)], [
    logged(other, { source: 'qoder', first_user_message: 'qoder task' }),
    logged(`${other}:subagent:q1`, { source: 'qoder', is_subagent: true }),
  ]);
  assert.equal(qoderOnly.length, 2);
  const qoderById = new Map(qoderOnly.map((row) => [row.session_id, row]));
  assert.deepEqual(qoderById.get(uuid).sources, ['ebpf']);
  assert.equal(qoderById.get(uuid).subagent_count, 0);
  assert.equal(qoderById.get(other).subagent_count, 1);

  const mixed = merge([captured(uuid)], [
    logged(`${other}:subagent:q1`, { source: 'qoder', is_subagent: true }),
    logged(codexStem, { source: 'codex', first_user_message: 'codex task' }),
    logged(`${codexStem}:subagent:c1`, { source: 'codex', is_subagent: true }),
  ]);
  const mixedById = new Map(mixed.map((row) => [row.session_id, row]));
  assert.equal(mixed.length, 2);
  assert.deepEqual(mixedById.get(uuid).sources, ['ebpf', 'log']);
  assert.equal(mixedById.get(uuid).subagent_count, 1);
  assert.equal(mixedById.get(uuid).first_message, 'codex task');
  assert.ok(mixedById.has(`${other}:subagent:q1`));
});

test('exact-ID sessions and subagents take precedence over Codex rollout aliases', () => {
  const uuid = '00000000-0000-0000-0000-000000000999';
  const rollout = `rollout-2026-10-07T08-00-00-${uuid}`;

  const exactChildWins = merge([captured(uuid)], [
    logged(`${uuid}:subagent:exact`, { source: 'qoder', is_subagent: true }),
    logged(`${rollout}:subagent:first`, { source: 'codex', is_subagent: true }),
  ]);
  const childById = new Map(exactChildWins.map((row) => [row.session_id, row]));
  assert.equal(exactChildWins.length, 2);
  assert.equal(childById.get(uuid).subagent_count, 1);
  assert.ok(childById.has(`${rollout}:subagent:first`));

  const exactParentWins = merge([captured(uuid)], [
    logged(uuid, { source: 'qoder', first_user_message: 'exact parent' }),
    logged(rollout, { source: 'codex', first_user_message: 'rollout parent' }),
  ]);
  const parentById = new Map(exactParentWins.map((row) => [row.session_id, row]));
  assert.equal(exactParentWins.length, 2);
  assert.deepEqual(parentById.get(uuid).sources, ['ebpf', 'log']);
  assert.equal(parentById.get(uuid).first_message, 'exact parent');
  assert.ok(parentById.has(rollout));
});

test('composite subagent stems and duplicate log rows keep clean identities and sources', () => {
  const outerUuid = '00000000-0000-0000-0000-000000000111';
  const innerUuid = '00000000-0000-0000-0000-000000000222';
  const composite = `rollout-2026-10-08T08-00-00-${outerUuid}:subagent:child-${innerUuid}`;
  const result = merge([captured(innerUuid)], [
    logged(composite, { source: 'codex', is_subagent: false, first_user_message: 'nested run' }),
    logged(`${composite}:subagent:leaf`, { source: 'codex', is_subagent: true }),
  ]);
  const byId = new Map(result.map((row) => [row.session_id, row]));
  assert.equal(result.length, 2);
  assert.deepEqual(byId.get(innerUuid).sources, ['ebpf']);
  assert.equal(byId.get(innerUuid).subagent_count, 0);
  assert.equal(byId.get(composite).subagent_count, 1);

  const deduped = merge([captured('dup')], [logged('dup'), logged('dup')]);
  assert.deepEqual(deduped[0].sources, ['ebpf', 'log']);
});

test('the production page keeps its public model export and consumes the same function', () => {
  const page = {};
  runInNewContext(readFileSync(process.env.AGENTSIGHT_SESSION_PAGE_BUILD, 'utf8'), {
    exports: page,
    require: (id) => id === '../utils/sessionModel' ? model : {},
  });
  assert.equal(page.mergeSessions, model.mergeSessions);
});
