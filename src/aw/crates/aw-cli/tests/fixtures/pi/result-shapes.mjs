/** Check the native tool result seen by early listeners and the following model request. */
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { createSession as nativeSession } from './submission-native.mjs';

const scenario = process.env.PI_STRICT_CASE;
const text = 'prefix PRIVATE_OUTPUT_SECRET suffix';
const masked = 'prefix [MASKED] suffix';
const native = { content: [{ type: 'text', text }], details: {} };
if (!scenario.startsWith('single')) {
  native.structuredContent = {
    output: scenario.startsWith('divergent') ? text + ' extra' : text,
    lines: 1,
  };
  native.details = { source: { format: 'plain' } };
  if (scenario === 'paired-strict') native.details.lookup = new Map([['private', text]]);
}
const events = [];

export async function createSession(options) {
  const result = await nativeSession({ ...options, toolName: 'bash' });
  const agent = result.session.agent;
  agent.state.tools.find(tool => tool.name === 'bash').execute = async () => native;
  agent.subscribe(event => {
    if (event.type === 'tool_execution_end') events.push(structuredClone(event));
  });
  return result;
}

export async function runWorker({ withSession }) {
  const original = structuredClone(native);
  const root = process.env.PI_TEST_ROOT;
  await withSession({ cwd: root }, session => session.prompt('inspect output'));
  assert.deepEqual(native, original);
  assert.equal(events.length, 1);
  const [{ isError, result }] = events;
  if (scenario === 'divergent-strict') {
    assert.equal(isError, true);
    assert.match(result.content[0].text, /withheld by policy/);
    assert.deepEqual(result.details, {});
    assert.equal(Object.hasOwn(result, 'structuredContent'), false);
    assert(!JSON.stringify(result).includes('PRIVATE_OUTPUT_SECRET'));
  } else {
    assert.equal(isError, false);
    const expected = structuredClone(original);
    if (scenario !== 'divergent-report') {
      expected.content[0].text = masked;
      if (expected.structuredContent) expected.structuredContent.output = masked;
    }
    if (scenario === 'paired-strict') expected.details.lookup = {};
    assert.deepEqual(result.content, expected.content);
    assert.deepEqual(result.details, expected.details);
    assert.deepEqual(result.structuredContent, expected.structuredContent);
  }
  writeFileSync(join(root, 'events.json'), JSON.stringify(events));
  console.log(JSON.stringify({ scenario }));
}
