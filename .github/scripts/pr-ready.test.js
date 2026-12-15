'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { draftStatus, run } = require('./pr-ready');

const DAY = 24 * 60 * 60 * 1000;
const START = Date.parse('2026-12-01T00:00:00Z');
const date = day => new Date(START + day * DAY).toISOString();
const event = (__typename, day) => ({ __typename, createdAt: date(day) });
const convert = day => event('ConvertToDraftEvent', day);
const ready = day => event('ReadyForReviewEvent', day);
const draft = { number: 42, state: 'OPEN', isDraft: true, createdAt: date(0) };
const legacy = { ...draft, createdAt: date(-10) };
const restored = { ...draft, isDraft: false };

function fixture({
  action = 'opened', operation, numbers = '42', pr = draft, events = [],
  day = 10, comments = [], since = '2026-12-01T00:00:00Z',
} = {}) {
  const writes = [];
  const logs = [];
  const context = {
    repo: { owner: 'agentic-os-org', repo: 'ANOLISA' },
    eventName: 'pull_request_target',
    payload: { action, pull_request: { number: 42, draft: true } },
  };
  if (operation === 'schedule') {
    context.eventName = 'schedule';
    context.payload = {};
  } else if (operation) {
    context.eventName = 'workflow_dispatch';
    context.payload = { inputs: { operation, numbers } };
  }
  const pulls = {
    list: async () => [
      { number: 42, draft: true, state: 'open', updated_at: date(day) },
      { number: 43, draft: false, state: 'open', updated_at: date(day) },
    ],
    update: async args => writes.push(['close', args.pull_number, args.state]),
  };
  const issues = {
    listComments: async () => comments,
    createComment: async args => {
      writes.push(['comment', args.issue_number, args.body]);
      comments.push({ user: { login: 'github-actions[bot]' }, body: args.body, created_at: date(day) });
    },
  };
  const github = {
    rest: { pulls, issues },
    paginate: async endpoint => endpoint(),
    graphql: async (_, { number, cursor }) => {
      assert.equal(number, 42);
      const offset = Number(cursor);
      const end = offset + 100;
      const timelineItems = {
        nodes: events.slice(offset, end),
        pageInfo: { hasNextPage: end < events.length, endCursor: String(end) },
      };
      return { repository: { pullRequest: { ...pr, timelineItems } } };
    },
  };
  const core = { info: message => logs.push(message), error: message => logs.push(message) };
  return {
    writes, logs, context, github,
    execute: mode => run({ github, core, context, mode, since, clock: () => START + day * DAY }),
  };
}

for (const action of ['opened', 'reopened']) {
  test(`${action} explains and closes a draft once`, async () => {
    const events = action === 'opened' ? [] : [event('ClosedEvent', 1), event('ReopenedEvent', 2)];
    const f = fixture({ action, events });
    await f.execute('apply');
    assert.equal(f.writes.length, 2);
    assert.match(f.writes[0][2], /your fork/);
    assert.deepEqual(f.writes[1], ['close', 42, 'closed']);
    await f.execute('apply');
    assert.equal(f.writes.filter(([type]) => type === 'comment').length, 1);
  });
}

test('conversion does not trigger immediate closure, even on a stale opened event', async () => {
  for (const action of ['converted_to_draft', 'opened', 'synchronize']) {
    const f = fixture({ action, events: [convert(9)] });
    await f.execute('apply');
    assert.deepEqual(f.writes, []);
  }
});

test('only time spent revising after activation counts, with exact boundaries', () => {
  const events = [convert(-9), ready(0), convert(1), ready(4), convert(8)];
  const at = delta => draftStatus(legacy, events, START, START + delta);
  assert.equal(at(10 * DAY - 1), 'revising');
  assert.equal(at(10 * DAY), 'remind');
  assert.equal(at(12 * DAY - 1), 'remind');
  assert.equal(at(12 * DAY), 'expired');
  assert.equal(draftStatus(restored, events, START, START + 14 * DAY), null);
  assert.equal(draftStatus(legacy, [convert(-1)], START, START + 10 * DAY), 'legacy');
});

test('scheduled reminders are deduplicated across scans and conversions', async () => {
  const comments = [];
  const f = fixture({ operation: 'schedule', comments, events: [convert(5)] });
  await f.execute('apply');
  await f.execute('apply');
  assert.equal(f.writes.length, 1);
  assert.match(f.writes[0][2], /5 of its 7/);
  const next = fixture({
    operation: 'scan', comments, day: 13, events: [convert(5), ready(10), convert(12)],
  });
  await next.execute('apply');
  assert.deepEqual(next.writes, []);
});

test('scans read all pages, explain expiry and close only a live draft', async () => {
  const events = [];
  for (let i = 0; i < 50; i++) events.push(convert(0), ready(0));
  events.push(convert(3));
  const f = fixture({ operation: 'schedule', events });
  await f.execute('apply');
  assert.match(f.writes[0][2], /7-day Draft revision limit/);
  assert.deepEqual(f.writes[1], ['close', 42, 'closed']);
  const race = fixture({ operation: 'scan', events });
  const post = race.github.rest.issues.createComment;
  race.github.rest.issues.createComment = async args => {
    await post(args);
    race.github.graphql = async () => ({ repository: { pullRequest: restored } });
  };
  await race.execute('apply');
  assert.deepEqual(race.writes.map(write => write[0]), ['comment']);
});

test('ignore closed, Ready or inconsistent states and reject incomplete histories', async () => {
  for (const pr of [restored, { ...draft, state: 'CLOSED' }]) {
    const f = fixture({ pr });
    await f.execute('apply');
    assert.deepEqual(f.writes, []);
  }
  assert.equal(draftStatus(draft, [ready(1)], START, START + DAY), null);
  const bad = fixture({ events: [convert(1), convert(2)] });
  await assert.rejects(bad.execute('apply'), /Missing end/);
  assert.deepEqual(bad.writes, []);
});

test('preview, default shadow and future activation never write', async () => {
  const preview = fixture({ operation: 'preview' });
  await preview.execute('apply');
  assert.deepEqual(preview.logs, ['Open PRs: 2. Open drafts: 1.', '42']);
  for (const options of [{}, { operation: 'schedule', events: [convert(1)] },
    { operation: 'notify', pr: legacy }, { since: '' }]) {
    const f = fixture(options);
    await f.execute();
    assert.deepEqual(f.writes, []);
  }
  const future = fixture({ since: date(20) });
  await future.execute('apply');
  assert.deepEqual(future.writes, []);
});

test('invalid mode, activation date and migration inputs fail before writes', async () => {
  await assert.rejects(fixture().execute('other'), /PR_READY_MODE/);
  for (const since of ['', '2026-02-30T00:00:00Z', 'bad']) {
    await assert.rejects(fixture({ since }).execute('apply'), /PR_READY_SINCE/);
  }
  for (const numbers of ['', '42,all', '0', Array(26).fill('42').join(',')]) {
    const batch = fixture({ operation: 'notify', numbers });
    await assert.rejects(batch.execute('apply'), /PR numbers/);
    assert.deepEqual(batch.writes, []);
  }
});

test('a missing timeline fails the scan without blocking later drafts', async () => {
  const f = fixture({ operation: 'schedule', events: [convert(5)] });
  const list = f.github.rest.pulls.list;
  f.github.rest.pulls.list = async () => [
    { number: 41, draft: true, state: 'open', updated_at: date(9) }, ...await list(),
  ];
  const read = f.github.graphql;
  f.github.graphql = async (query, args) => {
    if (args.number === 41) throw new Error('Timeline unavailable');
    return read(query, args);
  };
  await assert.rejects(f.execute('apply'), /PRs: 41/);
  assert.equal(f.writes.length, 1);
  assert.deepEqual(f.writes[0].slice(0, 2), ['comment', 42]);
});

test('legacy drafts need a trusted notice and 72 hours, even on repeated runs', async () => {
  const comments = [];
  const notify = fixture({ operation: 'notify', pr: legacy, numbers: '42, 42', comments, day: 1 });
  await notify.execute('apply');
  await notify.execute('apply');
  assert.equal(comments.length, 1);
  for (const options of [
    { operation: 'schedule' }, { day: 3.99 }, { comments: [] },
    { comments: [{ ...comments[0], user: { login: 'untrusted' } }] },
    { comments: [{ ...comments[0], created_at: 'bad' }] },
    { pr: restored }, { events: [ready(2), convert(3)] },
  ]) {
    const skip = fixture({ operation: 'close', pr: legacy, day: 4, comments, ...options });
    await skip.execute('apply');
    assert.deepEqual(skip.writes, []);
  }
  const eligible = fixture({ operation: 'close', pr: legacy, day: 4, comments });
  await eligible.execute('apply');
  assert.deepEqual(eligible.writes, [['close', 42, 'closed']]);
});
