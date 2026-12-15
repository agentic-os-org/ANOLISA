'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { run } = require('./pr-ready');

const draft = { number: 42, state: 'open', draft: true };
const ready = { ...draft, draft: false };
const closed = { ...draft, state: 'closed' };

function fixture({ action = 'opened', inputs, pr = draft, latest = pr, comments = [] } = {}) {
  const writes = [];
  const logs = [];
  let reads = 0;
  const context = {
    repo: { owner: 'agentic-os-org', repo: 'ANOLISA' },
    eventName: inputs ? 'workflow_dispatch' : 'pull_request_target',
    payload: inputs ? { inputs } : { action, pull_request: draft },
  };
  const pulls = {
    get: async () => ({ data: reads++ ? latest : pr }),
    list: async () => [draft, { ...ready, number: 43 }],
    update: async args => writes.push(['close', args.pull_number, args.state]),
  };
  const issues = {
    listComments: async () => comments,
    createComment: async args => writes.push(['comment', args.issue_number, args.body]),
  };
  const github = { rest: { pulls, issues }, paginate: async endpoint => endpoint() };
  const core = { info: message => logs.push(message) };
  return {
    writes, logs, context,
    execute: (mode = 'apply') => run({ github, core, context, mode }),
  };
}

for (const action of ['opened', 'reopened', 'converted_to_draft']) {
  test(`${action} explains and closes a draft, even without an issue`, async () => {
    const { execute, writes } = fixture({ action });
    await execute();
    assert.equal(writes.length, 2);
    assert.deepEqual(writes[0].slice(0, 2), ['comment', 42]);
    assert.match(writes[0][2], /your fork/);
    assert.deepEqual(writes[1], ['close', 42, 'closed']);
  });
}

test('reopening a draft reuses the existing explanation', async () => {
  const first = fixture();
  await first.execute();
  const comments = [{ user: { login: 'github-actions[bot]' }, body: first.writes[0][2] }];
  const reopened = fixture({ action: 'reopened', comments });
  await reopened.execute();
  assert.deepEqual(reopened.writes, [['close', 42, 'closed']]);
});

test('ignore unrelated events and stale drafts, including promotion during notification', async () => {
  for (const options of [{ pr: ready }, { pr: closed }, { action: 'synchronize' }]) {
    const { execute, writes } = fixture(options);
    await execute();
    assert.deepEqual(writes, []);
  }
  const initialReady = fixture();
  initialReady.context.payload.pull_request = ready;
  await initialReady.execute();
  assert.deepEqual(initialReady.writes, []);
  const { execute, writes } = fixture({ latest: ready });
  await execute();
  assert.deepEqual(writes.map(write => write[0]), ['comment']);
});

test('shadow and preview never mutate, invalid settings fail before writes', async () => {
  const shadow = fixture();
  await shadow.execute('shadow');
  await assert.rejects(shadow.execute('other'), /AUTOMATION_MODE/);
  assert.deepEqual(shadow.writes, []);
  const preview = fixture({ inputs: { operation: 'preview' } });
  await preview.execute();
  assert.deepEqual(preview.logs, ['Open drafts: 1', '42']);
  assert.deepEqual(preview.writes, []);
  for (const numbers of ['', '42,all', '0', Array(26).fill('42').join(',')]) {
    const batch = fixture({ inputs: { operation: 'notify', numbers } });
    await assert.rejects(batch.execute(), /PR numbers/);
    assert.deepEqual(batch.writes, []);
  }
});

test('migration requires a trusted notice and 72 full hours for each PR', async () => {
  const inputs = { operation: 'notify', numbers: '42, 42' };
  const notice = fixture({ inputs });
  await notice.execute();
  assert.equal(notice.writes.length, 1);
  const comment = {
    user: { login: 'github-actions[bot]' },
    body: notice.writes[0][2],
    created_at: new Date(Date.now() - 72 * 3600000).toISOString(),
  };
  const repeat = fixture({ inputs, comments: [comment] });
  await repeat.execute();
  assert.deepEqual(repeat.writes, []);

  const close = { operation: 'close', numbers: '42' };
  for (const comments of [
    [], [{ ...comment, user: { login: 'contributor' } }],
    [{ ...comment, created_at: new Date().toISOString() }],
    [{ ...comment, created_at: 'bad date' }],
  ]) {
    const early = fixture({ inputs: close, comments });
    await early.execute();
    assert.deepEqual(early.writes, []);
  }
  const eligible = fixture({ inputs: close, comments: [comment] });
  await eligible.execute();
  assert.deepEqual(eligible.writes, [['close', 42, 'closed']]);
  const promoted = fixture({ inputs: close, comments: [comment], latest: ready });
  await promoted.execute();
  assert.deepEqual(promoted.writes, []);
});
