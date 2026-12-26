'use strict';

const { createHash } = require('node:crypto');

const DAY = 24 * 60 * 60 * 1000;
const REMINDER = 7 * DAY;
const EXPIRY = 14 * DAY;
const REVIEW_WINDOW = 7 * DAY;
const MAX_UPDATES = 2;
const POLICY = 'https://github.com/agentic-os-org/ANOLISA/blob/main/specs/issue-claim-and-pr-lifecycle.md#draft-inactivity';
const BOT = 'github-actions[bot]';

// Preserve section hints and context to distinguish identical edits in
// different functions. A pure line-number shift should keep the same digest.
function patchDigest(files) {
  const hash = createHash('sha256');
  for (const file of files) {
    const changes = file.patch?.replace(/^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@/gm, '@@');
    hash.update(JSON.stringify([
      file.filename, file.previous_filename, file.status,
      changes || file.sha,
    ]));
  }
  return hash.digest('hex');
}

function timestamp(value) {
  const time = Date.parse(value);
  if (!Number.isFinite(time)) throw new Error('Invalid activity timestamp');
  return time;
}

// State changes and updated_at never enter this calculation. Keep the last
// patch across Ready and closed intervals, including a subsequent reopen.
function activity(pr, previous, digest, comments, now, simulate = false) {
  let baseline = previous?.baseline ?? now;
  if (previous && previous.digest !== digest) baseline = now;
  baseline = Math.max(baseline, timestamp(pr.created_at));

  const updates = [];
  for (const comment of comments) {
    if (comment.user?.type !== 'User') continue;
    const at = timestamp(comment.created_at);
    if (comment.user.id !== pr.user.id &&
        ['OWNER', 'MEMBER', 'COLLABORATOR'].includes(comment.author_association) &&
        /^\/draft-progress[ \t]+\S/.test(comment.body)) {
      baseline = Math.max(baseline, at);
    } else if (comment.user.id === pr.user.id && comment.body?.trim()) {
      updates.push(at);
    }
  }

  // Persist consumed credits so editing or deleting a reply cannot buy more.
  let credits = previous?.baseline === baseline ? previous.credits : 0;
  let lastProgress = Math.max(baseline, previous?.lastProgress ?? 0);
  for (const at of updates.sort((a, b) => a - b)) {
    if (credits >= MAX_UPDATES) break;
    if (at > lastProgress) {
      lastProgress = at;
      credits++;
    }
  }
  const state = { head: pr.head.sha, baseline, digest, lastProgress, credits };
  if (now - lastProgress < REMINDER) return { state, decision: 'active' };

  const marker = `<!-- anolisa-draft-idle:${lastProgress} -->`;
  const notice = botComment(comments, marker);
  const samePeriod = lastProgress === previous?.lastProgress;
  // No simulated timestamp can authorize a live closure. An actual bot
  // comment always supersedes the simulation, even during a shadow run.
  if (simulate && samePeriod && !notice && previous.shadowRemindedAt != null) {
    state.shadowRemindedAt = previous.shadowRemindedAt;
  }
  const notifiedAt = notice ? timestamp(notice.created_at) : state.shadowRemindedAt;
  if (notifiedAt == null) return { state, marker, decision: 'remind' };

  if (samePeriod && previous.reviewNoticeAt === notifiedAt) {
    state.reviewNoticeAt = notifiedAt;
    state.changeRequestedAt = previous.changeRequestedAt;
  }
  if (now - lastProgress < EXPIRY || now - notifiedAt < REMINDER) {
    return { state, decision: 'waiting' };
  }

  const closeMarker = `<!-- anolisa-draft-close:${lastProgress}:${notifiedAt} -->`;
  const explained = Boolean(botComment(comments, closeMarker));
  return { state, marker, decision: 'close', notice, notifiedAt, closeMarker, explained };
}

function botComment(comments, marker) {
  return comments.find(comment =>
    comment.user?.login === BOT && comment.body?.split(/\r?\n/, 1)[0] === marker
  );
}

// Only read reviews for a draft that would otherwise close. Keep the first
// eligible timestamp even if that review is later dismissed.
async function firstChangeRequest(github, repo, pr, after) {
  // Fetch only requests for changes and leave the REST budget for comments.
  const candidates = [];
  let cursor = null;
  do {
    const { repository } = await github.graphql(`
      query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
        repository(owner: $owner, name: $repo) {
          pullRequest(number: $number) {
            reviews(first: 100, after: $cursor, states: [CHANGES_REQUESTED]) {
              nodes { author { __typename login } submittedAt }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
      }`, { ...repo, number: pr.number, cursor });
    const { nodes, pageInfo } = repository.pullRequest.reviews;
    for (const { author, submittedAt } of nodes) {
      if (author?.__typename !== 'User' || author.login === pr.user.login) continue;
      const at = timestamp(submittedAt);
      if (at > after) candidates.push({ login: author.login, at });
    }
    if (!pageInfo.hasNextPage) break;
    if (!pageInfo.endCursor || pageInfo.endCursor === cursor) throw new Error('Incomplete review history');
    cursor = pageInfo.endCursor;
  } while (cursor);
  candidates.sort((a, b) => a.at - b.at);
  for (const review of candidates) {
    const { data } = await github.rest.repos.getCollaboratorPermissionLevel({
      ...repo, username: review.login,
    });
    if (['write', 'maintain', 'admin'].includes(data.permission)) {
      return review.at;
    }
  }
  return null;
}

async function inspect({ github, repo, pr, previous, clock, simulate }) {
  const pull = { ...repo, pull_number: pr.number };
  let digest = previous?.digest;
  if (!digest || previous.head !== pr.head.sha) {
    const files = await github.paginate(github.rest.pulls.listFiles, { ...pull, per_page: 100 });
    if (!files.length || files.length >= 3000) throw new Error('Incomplete PR file list');
    digest = patchDigest(files);
  }
  const now = clock();
  if (!previous || previous.digest !== digest || now - previous.baseline < REMINDER) {
    return activity(pr, previous, digest, [], now, simulate);
  }

  const thread = { ...repo, issue_number: pr.number, per_page: 100 };
  const comments = await github.paginate(github.rest.issues.listComments, thread);
  if (pr.review_comments !== 0) {
    const inline = await github.paginate(github.rest.pulls.listReviewComments, {
      ...pull, per_page: 100, since: new Date(previous.baseline).toISOString(),
    });
    comments.push(...inline);
  }

  const result = activity(pr, previous, digest, comments, now, simulate);
  if (result.decision !== 'close') return result;

  const { state, notifiedAt } = result;
  const requested = state.changeRequestedAt ?? await firstChangeRequest(github, repo, pr, notifiedAt);
  if (requested != null) {
    state.reviewNoticeAt = notifiedAt;
    state.changeRequestedAt = requested;
    if (now - requested < REVIEW_WINDOW) return { state, decision: 'review-window' };
  }
  return result;
}

function progressGuidance(state) {
  const remaining = MAX_UPDATES - state.credits;
  const count = remaining === 1 ? '1 more progress comment' : '2 more progress comments';
  const options = remaining === 0
    ? 'Both author updates have been used for this period.'
    : `You can restart the clock with ${count} this period.`;
  return options + ' Push a changed patch or ask another maintainer to confirm design or test progress ' +
    'with `/draft-progress <reason or link>` to start a new period.';
}

function reminderBody({ state, marker }) {
  return [
    marker,
    'This draft has been idle for at least 7 days.',
    progressGuidance(state),
    'It may close after 14 idle days and at least 7 days from this reminder. ' +
      'The first request for changes from another maintainer after this reminder also gives you 7 days to respond.',
    `[Draft policy](${POLICY})`,
  ].join('\n\n');
}

function closureBody({ state, notice, closeMarker }) {
  return [
    closeMarker,
    `This draft is due to close after 14 idle days and at least 7 days since the [reminder](${notice.html_url}).`,
    `Last progress recorded at ${new Date(state.lastProgress).toISOString()}.`,
    'You can reopen this PR when work resumes. Reopening alone keeps the existing deadlines.',
    progressGuidance(state),
    `If we missed progress, request a component maintainer's review in this thread. [Draft policy](${POLICY})`,
  ].join('\n\n');
}

async function checkDraft({ github, core, repo, pr, previous, clock, budget, simulate }) {
  const options = { github, repo, pr, previous, clock, simulate };
  const result = await inspect(options);
  const { decision, state } = result;
  core.info(`#${pr.number} ${decision}, last progress ${new Date(state.lastProgress).toISOString()}`);
  if (simulate) {
    if (decision === 'remind') state.shadowRemindedAt = clock();
    if (decision === 'close') budget.wouldClose++;
    return state;
  }
  const explain = decision === 'close' && !result.explained;
  if (!['remind', 'close'].includes(decision) || budget.remaining < (explain ? 2 : 1)) return state;

  const pull = { ...repo, pull_number: pr.number };
  const thread = { ...repo, issue_number: pr.number };
  const readLive = async () => {
    const fresh = await inspect({ ...options, previous: state });
    if (fresh.decision !== decision || fresh.marker !== result.marker ||
        fresh.closeMarker !== result.closeMarker) return false;
    const { data } = await github.rest.pulls.get(pull);
    return data.state === 'open' && data.draft === true && data.head.sha === state.head;
  };
  if (!await readLive()) return state;
  if (decision === 'remind' || explain) {
    budget.remaining--;
    await github.rest.issues.createComment({
      ...thread, body: explain ? closureBody(result) : reminderBody(result),
    });
    // Post the reason first so a failed comment cannot leave a silent closure.
    if (!explain || !await readLive()) return state;
  }
  budget.remaining--;
  await github.rest.pulls.update({ ...pull, state: 'closed' });
  core.info(`Closed inactive draft #${pr.number}.`);
  return state;
}

async function run({ github, context, core, mode = 'shadow', previous = {}, clock = Date.now }) {
  if (!['apply', 'shadow'].includes(mode)) throw new Error('Invalid PR_READY_MODE');
  const { repo } = context;
  const scheduled = context.eventName === 'schedule';
  const apply = scheduled && mode === 'apply';
  const pulls = await github.paginate(github.rest.pulls.list, {
    ...repo, state: 'open', per_page: 100,
  });
  const drafts = pulls.filter(pr => pr.state === 'open' && pr.draft === true);
  core.info(`[${apply ? 'apply' : 'shadow'}] Open PRs: ${pulls.length}. Drafts: ${drafts.length}.`);
  const records = { ...previous };
  const failures = [];
  // Bound write bursts when a large cohort first reaches a threshold.
  const budget = { remaining: 25, wouldClose: 0 };
  for (const pr of drafts) {
    try {
      records[pr.number] = await checkDraft({
        github, core, repo, pr, previous: previous[pr.number], clock, budget, simulate: !apply,
      });
    } catch (error) {
      core.error(`#${pr.number}: ${error.message}`);
      failures.push(pr.number);
    }
  }
  if (!apply) core.info(`[shadow] Drafts eligible for closure: ${budget.wouldClose}`);
  if (failures.length) core.setFailed(`Inspect drafts: ${failures.join(', ')}`);
  return records;
}

module.exports = { activity, patchDigest, run };
