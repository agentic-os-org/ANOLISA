/** Acceptance predicates shared by live runs and negative evidence regressions. */
import assert from 'node:assert/strict';

export function blockedShell(mode, post, journal, attempts) {
  assert.equal(post, undefined, 'blocked tool must not reach Post');
  const scans = journal.map(entry => entry.record).filter(record =>
    record.kind === 'provider' && record.call?.step_id === 'sec-core.shell_scan.shell-scan');
  assert.equal(scans.length, attempts, 'expected one Shell scan per attempt');
  const failed = mode === 'shell_required_failure';
  for (const scan of scans) {
    assert.equal(scan.phase, 'completed');
    assert.equal(scan.status, failed ? 'error' : 'ok');
    // The bridge rejects rewrites after the original command passes the scan.
    if (failed) assert.equal(scan.failure_action, 'block');
    else assert.equal(scan.policy_block, mode === 'shell_denied');
  }
}

export function compressionCall(wires, native, command) {
  // The resident adapter assigns an AW UUID. Query keeps the model's ID.
  // The first Bash command is unique to this case, even on replay.
  assert.equal(native.tool_input.command, command);
  const calls = wires.filter(({ request }) => request.operation === 'post_tool');
  const selected = calls.filter(({ request }) => request.input.command === command);
  assert.equal(selected.length, 1, 'compression or tool replay detected');
  const [wire] = selected;
  const { attribution, input } = wire.request;
  assert.equal(attribution.session_id, native.session_id);
  assert(attribution.tool_use_id, 'missing AW invocation ID');
  assert.equal(calls.filter(({ request }) =>
    request.attribution.tool_use_id === attribution.tool_use_id).length, 1, 'reused AW invocation ID');
  assert.equal(input.tool_name, 'bash');
  assert.equal(input.content, native.tool_response.stdout, 'Tokenless missed the native Bash output');
  return wire;
}

export function modelText(messages) {
  return messages.flatMap(message => message.type === 'assistant'
    ? (message.message?.content ?? []).filter(block => block.type === 'text').map(block => block.text)
    : message.type === 'result' && typeof message.result === 'string' ? [message.result] : []).join('\n');
}

export function failedDelivery(delivered, messages, sentinel) {
  assert(delivered, 'failed native result was not delivered');
  assert.equal(delivered.is_error, true, 'final delivery lost the error flag');
  assert(JSON.stringify(delivered.content).includes(sentinel), 'final delivery lost checked stderr');
  assert(modelText(messages).includes(sentinel), 'model text did not quote checked stderr');
}
