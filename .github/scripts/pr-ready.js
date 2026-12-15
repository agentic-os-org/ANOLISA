'use strict';

const NOTICE = '<!-- anolisa-ready-pr:transition -->';
const CLOSURE = '<!-- anolisa-ready-pr:closure -->';
const HOUR = 60 * 60 * 1000;
const GRACE_MS = 72 * HOUR;
const REMINDER_MS = 5 * 24 * HOUR;
const LIMIT_MS = 7 * 24 * HOUR;
const REMINDER = '<!-- anolisa-ready-pr:reminder -->';
const EXPIRED = '<!-- anolisa-ready-pr:expired -->';
const GUIDANCE = [
  'Please keep work in progress in your fork and discuss the design on the issue.',
  'If this PR closes, finish the change, self-review and test it, then submit a Ready PR linking this thread.',
  'Your branch and any issue claim are unchanged.',
  '[Contribution guide](https://github.com/agentic-os-org/ANOLISA/blob/main/CONTRIBUTING.md#draft-prs-and-claiming)',
].join(' ');

function selectedNumbers(input) {
  const values = String(input || '').split(',').map(value => value.trim());
  if (values.length > 25 || values.some(value => !/^[1-9]\d{0,8}$/.test(value))) {
    throw new Error('Supply 1 to 25 comma-separated PR numbers.');
  }
  return [...new Set(values.map(Number))];
}

function openDraft(pr) {
  return pr.state === 'open' && pr.draft === true;
}

// Only conversions after activation consume time. An initial draft or a
// reopened draft cannot obtain a fresh revision window by changing state.
function draftStatus(pr, events, since, now) {
  if (pr.state !== 'OPEN' || pr.isDraft !== true) return null;
  let elapsed = 0;
  let start = null;
  let latest = null;
  for (const event of events) {
    const at = Date.parse(event.createdAt);
    if (!Number.isFinite(at) || at > now) throw new Error('Invalid PR timeline timestamp');
    if (at < since) continue;
    latest = event.__typename;
    if (latest === 'ConvertToDraftEvent') {
      if (start !== null) throw new Error('Missing end of draft interval');
      start = at;
    } else if (latest === 'ReadyForReviewEvent' || latest === 'ClosedEvent') {
      if (start !== null) {
        if (at < start) throw new Error('Out-of-order PR timeline');
        elapsed += at - start;
        start = null;
      }
    } else if (latest !== 'ReopenedEvent') {
      throw new Error('Unknown PR timeline event');
    }
  }
  if (start !== null) {
    elapsed += now - start;
    if (elapsed >= LIMIT_MS) return 'expired';
    if (elapsed >= REMINDER_MS) return 'remind';
    return 'revising';
  }
  // Ignore inconsistent snapshots while a state change is being published.
  if (latest === 'ReadyForReviewEvent' || latest === 'ClosedEvent') return null;
  if (latest === 'ReopenedEvent' || Date.parse(pr.createdAt) >= since) return 'initial';
  return 'legacy';
}

async function readStatus(github, repo, number, since, clock) {
  const events = [];
  let cursor = null;
  let pr;
  do {
    const { repository } = await github.graphql(`
      query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
        repository(owner: $owner, name: $repo) {
          pullRequest(number: $number) {
            state isDraft createdAt
            timelineItems(first: 100, after: $cursor, itemTypes: [
              CONVERT_TO_DRAFT_EVENT, READY_FOR_REVIEW_EVENT, CLOSED_EVENT, REOPENED_EVENT
            ]) {
              pageInfo { hasNextPage endCursor }
              nodes {
                __typename
                ... on ConvertToDraftEvent { createdAt }
                ... on ReadyForReviewEvent { createdAt }
                ... on ClosedEvent { createdAt }
                ... on ReopenedEvent { createdAt }
              }
            }
          }
        }
      }`, { ...repo, number, cursor });
    pr = repository.pullRequest;
    if (pr.state !== 'OPEN' || !pr.isDraft) return null;
    const { nodes, pageInfo } = pr.timelineItems;
    events.push(...nodes);
    if (!pageInfo.hasNextPage) break;
    cursor = pageInfo.endCursor;
    if (!cursor) throw new Error('Incomplete PR timeline');
  } while (cursor);
  return draftStatus(pr, events, since, clock());
}

async function processDraft({ github, repo, core, mode, operation, number, start, clock }) {
  const { pulls, issues } = github.rest;
  const migration = operation === 'notify' || operation === 'close';
  const current = () => readStatus(github, repo, number, start, clock);
  const status = await current();
  core.info(`[${mode}] #${number} ${status || 'no open draft'}`);
  if (!status || status === 'revising') return;
  if (migration && status !== 'legacy') return;
  if (!migration && status === 'legacy') return;
  if (mode === 'shadow') return;

  const thread = { ...repo, issue_number: number };
  const comments = await github.paginate(issues.listComments, { ...thread, per_page: 100 });
  function previous(marker) {
    return comments.find(comment =>
      comment.user?.login === 'github-actions[bot]' &&
      comment.body?.split(/\r?\n/, 1)[0] === marker
    );
  }

  if (operation === 'notify' || status === 'remind') {
    const reminder = status === 'remind';
    const marker = reminder ? REMINDER : NOTICE;
    if (previous(marker) || await current() !== status) return;
    const message = reminder
      ? 'This PR has spent at least 5 of its 7 cumulative days in Draft during revisions. ' +
        'Return it to Ready before the limit to continue review on this PR.'
      : 'ANOLISA now requires new PRs to be ready for review. If your work is complete, ' +
        'select **Ready for review** within 72 hours. After that, a maintainer may close this draft.';
    await issues.createComment({ ...thread, body: [marker, message, GUIDANCE].join('\n\n') });
    return;
  }

  if (migration) {
    const notified = Date.parse(previous(NOTICE)?.created_at);
    if (!Number.isFinite(notified) || notified < start || clock() - notified < GRACE_MS) {
      core.info(`#${number} needs a bot notice at least 72 hours old. Skipping.`);
      return;
    }
  } else {
    const expired = status === 'expired';
    const marker = expired ? EXPIRED : CLOSURE;
    if (!previous(marker)) {
      if (await current() !== status) return;
      const message = expired
        ? 'This PR reached the cumulative 7-day Draft revision limit.'
        : 'Please open or reopen upstream PRs only when ready for review.';
      await issues.createComment({ ...thread, body: [marker, message, GUIDANCE].join('\n\n') });
    }
  }

  // A promotion or a new conversion can supersede a queued close.
  if (await current() !== status) return;
  await pulls.update({ ...repo, pull_number: number, state: 'closed' });
  core.info(`Closed #${number} (${status}).`);
}

async function run({ github, context, core, mode = 'shadow', since, clock = Date.now }) {
  if (mode !== 'apply' && mode !== 'shadow') {
    throw new Error('PR_READY_MODE must be apply or shadow');
  }
  const { repo, payload } = context;
  const { pulls } = github.rest;
  const manual = context.eventName === 'workflow_dispatch';
  let operation;
  let numbers;
  if (manual) {
    operation = payload.inputs.operation;
    if (!['preview', 'notify', 'close', 'scan'].includes(operation)) {
      throw new Error('Unknown draft operation.');
    }
  } else if (context.eventName === 'schedule') {
    operation = 'scan';
  } else if (context.eventName === 'pull_request_target' &&
             ['opened', 'reopened'].includes(payload.action) &&
             payload.pull_request.draft === true) {
    operation = 'event';
    numbers = [payload.pull_request.number];
  } else {
    return;
  }

  // A fixed public start date protects pre-policy drafts from the scheduled
  // sweep. A missing date never enables writes, including on manual runs.
  const start = Date.parse(since);
  const canonical = Number.isFinite(start) ? new Date(start).toISOString() : '';
  const validStart = since && (since === canonical || since === canonical.replace('.000Z', 'Z'));
  if (operation !== 'preview' && !validStart) {
    if (mode === 'shadow' && !since) {
      core.info('No PR_READY_SINCE configured. Preview only.');
      if (operation === 'event') return;
      operation = 'preview';
    } else {
      throw new Error('Set PR_READY_SINCE to the UTC start time (YYYY-MM-DDTHH:mm:ssZ).');
    }
  }
  if (operation === 'scan' || operation === 'preview') {
    const openPulls = await github.paginate(pulls.list, {
      ...repo, state: 'open', per_page: 100,
    });
    const drafts = openPulls.filter(openDraft);
    core.info(`Open PRs: ${openPulls.length}. Open drafts: ${drafts.length}.`);
    if (operation === 'preview') {
      for (let offset = 0; offset < drafts.length; offset += 25) {
        core.info(drafts.slice(offset, offset + 25).map(pr => pr.number).join(','));
      }
      return;
    }
    numbers = drafts.filter(pr => Date.parse(pr.updated_at) >= start).map(pr => pr.number);
  } else if (manual) {
    numbers = selectedNumbers(payload.inputs.numbers);
  }
  if (clock() < start) {
    core.info('The configured policy start is in the future.');
    return;
  }

  // A single locked thread or unavailable timeline must not starve later PRs.
  const failures = [];
  for (const number of numbers) {
    try {
      await processDraft({ github, repo, core, mode, operation, number, start, clock });
    } catch (error) {
      if (operation !== 'scan') throw error;
      core.error(`#${number}: ${error.message}`);
      failures.push(number);
    }
  }
  if (failures.length) {
    throw new Error(`Check draft processing for PRs: ${failures.join(', ')}`);
  }
}

module.exports = { draftStatus, run };
