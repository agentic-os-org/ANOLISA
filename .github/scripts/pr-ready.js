'use strict';

const NOTICE = '<!-- anolisa-ready-pr:transition -->';
const CLOSURE = '<!-- anolisa-ready-pr:closure -->';
const GRACE_MS = 72 * 60 * 60 * 1000;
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

async function run({ github, context, core, mode }) {
  if (mode !== 'apply' && mode !== 'shadow') {
    throw new Error('COMMUNITY_AUTOMATION_MODE must be apply or shadow');
  }
  const { repo, payload } = context;
  const { pulls, issues } = github.rest;
  const manual = context.eventName === 'workflow_dispatch';
  if (manual && payload.inputs.operation === 'preview') {
    const openPulls = await github.paginate(pulls.list, {
      ...repo, state: 'open', per_page: 100,
    });
    const numbers = openPulls.filter(openDraft).map(pr => pr.number);
    core.info(`Open drafts: ${numbers.length}`);
    for (let start = 0; start < numbers.length; start += 25) {
      core.info(numbers.slice(start, start + 25).join(','));
    }
    return;
  }

  let numbers;
  if (manual) {
    if (!['notify', 'close'].includes(payload.inputs.operation)) {
      throw new Error('Unknown migration operation.');
    }
    numbers = selectedNumbers(payload.inputs.numbers);
  } else {
    if (context.eventName !== 'pull_request_target' ||
        !['opened', 'reopened', 'converted_to_draft'].includes(payload.action) ||
        payload.pull_request.draft !== true) {
      return;
    }
    numbers = [payload.pull_request.number];
  }

  for (const number of numbers) {
    const pull = { ...repo, pull_number: number };
    const thread = { ...repo, issue_number: number };
    if (!openDraft((await pulls.get(pull)).data)) {
      core.info(`#${number} is no longer an open draft. Skipping.`);
      continue;
    }

    const comments = await github.paginate(issues.listComments, { ...thread, per_page: 100 });
    const prior = comments.find(comment =>
      comment.user?.login === 'github-actions[bot]' &&
      comment.body?.split(/\r?\n/, 1)[0] === (manual ? NOTICE : CLOSURE)
    );
    if (manual && payload.inputs.operation === 'notify') {
      if (prior) {
        core.info(`#${number} already notified at ${prior.created_at}.`);
        continue;
      }
      core.info(`[${mode}] Notify #${number}.`);
      if (mode === 'apply') {
        await issues.createComment({
          ...thread,
          body: [
            NOTICE,
            'ANOLISA now accepts only PRs ready for review.',
            'If this change is ready, select **Ready for review** within 72 hours of this comment.',
            'After that a maintainer may close this PR if it is still a draft.',
            GUIDANCE,
          ].join('\n\n'),
        });
      }
      continue;
    }

    if (manual) {
      const notified = Date.parse(prior?.created_at);
      if (!Number.isFinite(notified) || Date.now() - notified < GRACE_MS) {
        core.info(`#${number} needs a bot notice at least 72 hours old. Skipping.`);
        continue;
      }
    }
    core.info(`[${mode}] Close draft #${number}.`);
    if (mode === 'shadow') continue;
    if (!manual && !prior) {
      await issues.createComment({
        ...thread,
        body: [
          CLOSURE,
          'Thank you for contributing. ANOLISA closes draft PRs automatically.',
          GUIDANCE,
        ].join('\n\n'),
      });
    }

    // Comment pagination and posting can outlast a transition to Ready.
    if (openDraft((await pulls.get(pull)).data)) {
      await pulls.update({ ...pull, state: 'closed' });
    } else {
      core.info(`#${number} changed state. Skipping.`);
    }
  }
}

module.exports = { run };
