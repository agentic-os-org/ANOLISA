'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const { patchDigest, run } = require('./pr-ready');

const START = Date.parse('2026-12-01T00:00:00Z');
const DAY = 86400000;
const date = day => new Date(START + day * DAY).toISOString();
const author = { id: 1, login: 'author', type: 'User' };
const bot = { id: 2, login: 'github-actions[bot]', type: 'Bot' };
const reviewer = { id: 3, login: 'reviewer', type: 'User' };

function comment(user, day, body, association = 'NONE') {
  return { user, created_at: date(day), body, author_association: association };
}

function fixture() {
  const pr = {
    number: 42, user: author, state: 'open', draft: true, head: { sha: 'one' },
    created_at: date(0), updated_at: date(0),
  };
  const files = [{ filename: 'a', sha: 'one', status: 'modified', patch: '@@ -1 +1 @@\n-a\n+b' }];
  const comments = [];
  const inline = [];
  const reviews = [];
  const logs = [];
  const writes = [];
  const errors = [];
  let now;
  const pulls = {
    list: async () => [pr],
    listFiles: async () => files,
    listReviewComments: async () => inline,
    get: async () => ({ data: pr }),
    update: async args => {
      writes.push(['close', args.pull_number]);
      pr.state = args.state;
    },
  };
  const issues = {
    listComments: async () => [...comments],
    createComment: async args => {
      const posted = comment(bot, now, args.body);
      posted.html_url = `https://github.com/example/project/pull/42#issuecomment-${comments.length + 1}`;
      comments.push(posted);
      const type = args.body.startsWith('<!-- anolisa-draft-close:') ? 'explain' : 'remind';
      writes.push([type, args.issue_number]);
    },
  };
  const repos = {
    getCollaboratorPermissionLevel: async ({ username }) => ({
      data: { permission: username === reviewer.login ? 'write' : 'read' },
    }),
  };
  const github = {
    rest: { pulls, issues, repos },
    paginate: (endpoint, params) => endpoint(params),
    graphql: async (query, { cursor }) => {
      assert.match(query, /states: \[CHANGES_REQUESTED\]/);
      const requests = reviews.filter(review => review.state === 'CHANGES_REQUESTED');
      const offset = Number(cursor);
      const nodes = requests.slice(offset, offset + 100).map(review => ({
        author: { __typename: review.user.type, login: review.user.login },
        submittedAt: review.submitted_at,
      }));
      const pageInfo = { hasNextPage: requests.length > offset + 100, endCursor: String(offset + 100) };
      return { repository: { pullRequest: { reviews: { nodes, pageInfo } } } };
    },
  };
  const core = {
    info: message => logs.push(message),
    error: value => errors.push(value),
    setFailed: value => errors.push(value),
  };
  let previous = {};
  async function scan(day, mode = 'apply', eventName = 'schedule') {
    now = day;
    const context = { eventName, repo: { owner: 'agentic-os-org', repo: 'ANOLISA' } };
    const next = await run({ github, core, context, mode, previous, clock: () => START + day * DAY });
    if (eventName === 'schedule') previous = JSON.parse(JSON.stringify(next));
    return next[42];
  }
  return { pr, files, comments, inline, reviews, scan, writes, logs, errors, pulls, issues, repos, github };
}

test('draft is welcome, reminded once at 7 days and closed at 14 days', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(6.99);
  assert.deepEqual(f.writes, []);
  await f.scan(7);
  await f.scan(8);
  await f.scan(13.99);
  assert.deepEqual(f.writes, [['remind', 42]]);
  await f.scan(14);
  assert.deepEqual(f.writes, [['remind', 42], ['explain', 42], ['close', 42]]);
  const reason = f.comments.at(-1).body;
  assert.ok(reason.includes(f.comments[0].html_url));
  assert.ok(reason.includes(date(0)));
  assert.match(reason, /reopen/i);
  assert.match(reason, /maintainer's review/);
});

test('old drafts and missed scans still get a full week after the actual reminder', async () => {
  const f = fixture();
  await f.scan(50);
  assert.deepEqual(f.writes, []);
  await f.scan(80);
  await f.scan(86.99);
  assert.equal(f.pr.state, 'open');
  await f.scan(87);
  assert.equal(f.pr.state, 'closed');
});

test('Ready and closed PRs are safe, toggling or reopening does not reset progress', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  f.pr.draft = false;
  await f.scan(14);
  assert.equal(f.pr.state, 'open');
  f.pr.draft = true;
  f.pr.state = 'closed';
  await f.scan(15);
  assert.equal(f.writes.length, 1);
  f.pr.state = 'open';
  f.pr.updated_at = date(16);
  await f.scan(16);
  assert.deepEqual(f.writes, [['remind', 42], ['explain', 42], ['close', 42]]);
  f.pr.state = 'open';
  f.pr.head.sha = 'revised';
  f.files[0].patch = '+new content';
  await f.scan(18);
  assert.equal(f.pr.state, 'open');
});

test('rebases, metadata and empty commits with the same patch preserve the clock', async () => {
  const f = fixture();
  await f.scan(0);
  f.pr.updated_at = date(6);
  f.pr.head.sha = 'rebased';
  f.files[0].patch = '@@ -21 +21 @@\n-a\n+b';
  f.files[0].sha = 'another blob';
  await f.scan(7);
  f.pr.head.sha = 'empty commit';
  await f.scan(14);
  assert.equal(f.pr.state, 'closed');
  assert.notEqual(patchDigest([{ filename: 'x', sha: 'a' }]), patchDigest([{ filename: 'x', sha: 'b' }]));
});

test('moving the same edit to another function invalidates the old reminder', async () => {
  const f = fixture();
  const patch = (name, offset) =>
    `@@ -${offset},3 +${offset},3 @@ function ${name}() {\n-return false;\n+return true;\n }`;
  f.files[0].patch = patch('read', 3);
  const initial = await f.scan(0);
  await f.scan(7);
  f.files[0].patch = patch('read', 20);
  assert.equal(initial.digest, patchDigest(f.files));
  f.pr.head.sha = 'moved';
  f.files[0].patch = patch('write', 20);
  const moved = await f.scan(13);
  assert.notEqual(moved.digest, initial.digest);
  assert.equal(moved.lastProgress, START + 13 * DAY);
  await f.scan(14);
  assert.equal(f.pr.state, 'open');
  assert.equal(f.writes.length, 1);
});

test('nearby context distinguishes two edits without a function hint', () => {
  const patch = context => patchDigest([{ filename: 'a', patch: `@@ -1 +1 @@\n ${context}\n-a\n+b` }]);
  assert.notEqual(patch('left'), patch('right'));
});

test('content changes invalidate previous reminders and restart both deadlines', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  f.pr.head.sha = 'two';
  f.files[0].patch = '+fixed';
  await f.scan(13);
  await f.scan(19);
  assert.equal(f.writes.length, 1);
  await f.scan(20);
  assert.equal(f.writes.length, 2);
  await f.scan(27);
  assert.equal(f.pr.state, 'closed');
});

test('only two author updates count, including inline replies and deleted comments', async () => {
  const f = fixture();
  await f.scan(0);
  f.comments.push(comment(author, 3, 'working on it'));
  f.inline.push(comment(author, 6, 'still planned'));
  assert.equal((await f.scan(8)).credits, 2);
  f.comments.length = 0;
  f.comments.push(comment(author, 10, 'again'), comment(bot, 12, 'CI passed'));
  f.inline.push(comment(reviewer, 12, 'ping'));
  assert.equal((await f.scan(13)).lastProgress, START + 6 * DAY);
  await f.scan(20);
  assert.equal(f.pr.state, 'closed');
});

test('independent confirmation records design or test progress and renews credits', async () => {
  const f = fixture();
  await f.scan(0);
  f.comments.push(comment(author, 1, 'one'), comment(author, 2, 'two'));
  f.comments.push(comment(author, 8, '/draft-progress self', 'MEMBER'));
  f.comments.push(comment(reviewer, 8, '/draft-progress outsider'));
  await f.scan(9);
  assert.equal(f.writes.length, 1);
  f.comments.push(comment(reviewer, 10, '/draft-progress verified benchmark results', 'MEMBER'));
  const state = await f.scan(16);
  assert.equal(state.credits, 0);
  assert.equal(state.lastProgress, START + 10 * DAY);
  assert.equal(f.pr.state, 'open');
});

test('a spoofed marker cannot authorize closure', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  f.comments[0].user = reviewer;
  await f.scan(14);
  assert.deepEqual(f.writes, [['remind', 42], ['remind', 42]]);
});

test('recheck live draft, head and recent comments before writes', async () => {
  for (const changed of [{ draft: false }, { state: 'closed' }, { head: { sha: 'new' } }]) {
    const f = fixture();
    await f.scan(0);
    await f.scan(7);
    f.pulls.get = async () => ({ data: { ...f.pr, ...changed } });
    await f.scan(14);
    assert.equal(f.writes.length, 1);
  }
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  let reads = 0;
  f.issues.listComments = async () => {
    if (++reads === 2) f.comments.push(comment(author, 14, 'results available'));
    return [...f.comments];
  };
  await f.scan(14);
  assert.equal(f.writes.length, 1);
});

test('shadow, manual preview and invalid modes never mutate PRs', async () => {
  const f = fixture();
  await f.scan(0, 'shadow');
  await f.scan(7, 'shadow');
  await f.scan(15, 'apply', 'workflow_dispatch');
  await assert.rejects(f.scan(15, 'typo'), /PR_READY_MODE/);
  assert.deepEqual(f.writes, []);
});

test('reminder and closure guidance reflect the remaining author updates', async () => {
  for (const used of [0, 1, 2]) {
    const f = fixture();
    await f.scan(0);
    for (let i = 1; i <= used; i++) f.comments.push(comment(author, i, 'progress'));
    await f.scan(7 + used);
    await f.scan(14 + used);
    const messages = f.comments.filter(c => c.user === bot);
    assert.equal(messages.length, 2);
    for (const message of messages) {
      assert.match(message.body, /draft-progress/);
      if (used === 2) {
        assert.match(message.body, /Both author updates have been used/);
        assert.doesNotMatch(message.body, /more progress comment|share progress/i);
      } else {
        assert.ok(message.body.includes(`${2 - used} more progress comment`));
      }
    }
  }
});

test('shadow simulates both deadlines, but apply needs a real notice and full grace', async () => {
  const f = fixture();
  await f.scan(0, 'shadow');
  const simulated = await f.scan(7, 'shadow');
  assert.equal(simulated.shadowRemindedAt, START + 7 * DAY);
  await f.scan(13.99, 'shadow');
  assert.match(f.logs.at(-1), /eligible for closure: 0$/);
  await f.scan(14, 'shadow');
  assert.match(f.logs.at(-1), /eligible for closure: 1$/);
  assert.deepEqual(f.writes, []);
  const live = await f.scan(20);
  assert.equal(live.shadowRemindedAt, undefined);
  assert.deepEqual(f.writes, [['remind', 42]]);
  await f.scan(21, 'shadow');
  assert.match(f.logs.at(-1), /eligible for closure: 0$/);
  await f.scan(26.99);
  assert.equal(f.pr.state, 'open');
  await f.scan(27);
  assert.equal(f.pr.state, 'closed');
});

test('late shadow notices and renewed progress invalidate earlier simulated deadlines', async () => {
  const f = fixture();
  await f.scan(0, 'shadow');
  await f.scan(15, 'shadow');
  await f.scan(21, 'shadow');
  assert.match(f.logs.at(-1), /eligible for closure: 0$/);
  f.inline.push(comment(author, 21, 'results'));
  const active = await f.scan(22, 'shadow');
  assert.equal(active.shadowRemindedAt, undefined);
  await f.scan(28, 'shadow');
  assert.match(f.logs.at(-1), /eligible for closure: 0$/);
  await f.scan(35, 'shadow');
  assert.match(f.logs.at(-1), /eligible for closure: 1$/);
});

function changesRequested(day, user = reviewer) {
  return { user, state: 'CHANGES_REQUESTED', submitted_at: date(day) };
}

test('first request for changes after notice protects a returning draft for seven days', async () => {
  for (const mode of ['apply', 'shadow']) {
    const f = fixture();
    await f.scan(0, mode);
    f.comments.push(comment(author, 1, 'one'), comment(author, 2, 'two'));
    await f.scan(9, mode);
    f.pr.draft = false;
    await f.scan(10, mode);
    f.reviews.push(changesRequested(25));
    f.comments.push(comment(author, 25, 'working on feedback'));
    f.pr.draft = true;
    const protectedState = await f.scan(26, mode);
    assert.equal(protectedState.changeRequestedAt, START + 25 * DAY);
    assert.equal(protectedState.lastProgress, START + 2 * DAY);
    assert.equal(protectedState.credits, 2);
    f.reviews[0].state = 'DISMISSED';
    f.reviews.push(changesRequested(30));
    await f.scan(31.99, mode);
    assert.equal(f.pr.state, 'open');
    await f.scan(32, mode);
    if (mode === 'apply') {
      assert.equal(f.pr.state, 'closed');
    } else {
      assert.match(f.logs.at(-1), /eligible for closure: 1$/);
      assert.deepEqual(f.writes, []);
    }
  }
});

test('only the earliest qualified human request after the reminder counts', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  f.reviews.push(...Array(100).fill(changesRequested(1)));
  f.reviews.push(changesRequested(13), changesRequested(6), changesRequested(9),
    changesRequested(8, author), changesRequested(8, bot),
    changesRequested(8, { id: 99, login: 'reader', type: 'User' }),
    { ...changesRequested(8), state: 'COMMENTED' });
  const state = await f.scan(14);
  assert.equal(state.changeRequestedAt, START + 9 * DAY);
  await f.scan(16);
  assert.equal(f.pr.state, 'closed');
});

test('a new patch releases the old review window and starts a fresh period', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  f.reviews.push(changesRequested(13));
  await f.scan(14);
  f.pr.head.sha = 'two';
  f.files[0].patch = '+changed';
  const reset = await f.scan(15);
  assert.equal(reset.changeRequestedAt, undefined);
  await f.scan(22);
  f.reviews.push(changesRequested(28));
  const state = await f.scan(29);
  assert.equal(state.changeRequestedAt, START + 28 * DAY);
  assert.equal(f.pr.state, 'open');
});

test('permission errors or a failed explanation prevent closure', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  f.reviews.push(changesRequested(13));
  f.repos.getCollaboratorPermissionLevel = async () => { throw new Error('unavailable'); };
  await f.scan(14);
  assert.equal(f.pr.state, 'open');
  assert.match(f.errors[0], /unavailable/);
  f.reviews.length = 0;
  f.issues.createComment = async () => { throw new Error('locked'); };
  await f.scan(15);
  assert.equal(f.pr.state, 'open');
  assert.ok(f.errors.some(error => error.includes('locked')));
});

test('a promotion after the explanation stops closure and retries avoid duplicate feedback', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  const post = f.issues.createComment;
  f.issues.createComment = async args => {
    await post(args);
    f.pr.draft = false;
  };
  await f.scan(14);
  assert.equal(f.pr.state, 'open');
  f.pr.draft = true;
  await f.scan(16);
  assert.deepEqual(f.writes, [['remind', 42], ['explain', 42], ['close', 42]]);
});

test('a new review between the decision and the final read defers closure', async () => {
  const f = fixture();
  await f.scan(0);
  await f.scan(7);
  let attempt = 0;
  const read = f.github.graphql;
  f.github.graphql = async (...args) => {
    if (++attempt === 2) f.reviews.push(changesRequested(13));
    return read(...args);
  };
  await f.scan(14);
  assert.deepEqual(f.writes, [['remind', 42]]);
});

test('reserve both writes for an explained closure at the batch boundary', async () => {
  const f = fixture();
  const drafts = Array.from({ length: 13 }, (_, i) => ({ ...f.pr, number: i + 1 }));
  f.pulls.list = async () => drafts;
  f.pulls.get = async args => ({ data: drafts[args.pull_number - 1] });
  const threads = new Map();
  f.issues.listComments = async args => threads.get(args.issue_number) ?? [];
  f.issues.createComment = async args => {
    const comments = threads.get(args.issue_number) ?? [];
    comments.push({ ...comment(bot, 7, args.body), html_url: 'https://example.org/reminder' });
    threads.set(args.issue_number, comments);
    f.writes.push(['comment', args.issue_number]);
  };
  f.pulls.update = async args => f.writes.push(['close', args.pull_number]);
  await f.scan(0);
  await f.scan(7);
  f.writes.length = 0;
  await f.scan(14);
  assert.deepEqual(f.errors, []);
  assert.equal(f.writes.length, 24);
  assert.equal(f.writes.filter(([action]) => action === 'close').length, 12);
  assert.equal(threads.get(13).length, 1);
});

test('failed lookups preserve history and do not starve later PRs', async () => {
  const f = fixture();
  await f.scan(0);
  const second = { ...f.pr, number: 43, head: { sha: 'other' } };
  f.pulls.list = async () => [f.pr, second];
  f.pulls.get = async () => ({ data: second });
  await f.scan(1);
  f.pr.head.sha = 'unknown';
  f.pulls.listFiles = async () => [];
  const state = await f.scan(8);
  assert.equal(state.head, 'one');
  assert.deepEqual(f.writes, [['remind', 43]]);
  assert.match(f.errors.at(-1), /42/);
});

test('first promotion can notify, subsequent transitions cannot', async () => {
  const source = fs.readFileSync(path.join(__dirname, '../workflows/pr-opened.yml'), 'utf8');
  const script = source.split('id: promotion')[1].split('script: |\n')[1].split('\n\n')[0];
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  const check = new AsyncFunction('github', 'context', 'core', script);
  for (const [events, expected] of [
    [['ReadyForReviewEvent'], true], [[], false],
    [['ConvertToDraftEvent', 'ReadyForReviewEvent'], false],
    [['ReadyForReviewEvent', 'ConvertToDraftEvent'], false],
  ]) {
    const timelineItems = { nodes: events.map(__typename => ({ __typename })) };
    const github = { graphql: async () => ({
      repository: { pullRequest: { state: 'OPEN', isDraft: false, timelineItems } },
    }) };
    const context = { repo: {}, payload: { pull_request: { number: 42 } } };
    const core = { setOutput: (name, value) => assert.deepEqual([name, value], ['first', String(expected)]) };
    await check(github, context, core);
  }
});
