import assert from 'node:assert/strict';
import test from 'node:test';
import { blockedShell, compressionCall, failedDelivery, modelText } from './post-evidence.mjs';

test('short policy distinguishes AW blocks from native refusals and tool failures', () => {
  const scan = { kind: 'provider', phase: 'completed', call: { step_id: 'sec-core.shell_scan.shell-scan' } };
  const denied = { ...scan, status: 'ok', policy_block: true };
  const failed = { ...scan, status: 'error', failure_action: 'block' };
  const allowed = { ...scan, status: 'ok', policy_block: false };
  const check = (mode, record, post) => blockedShell(mode, post, [{ record }], 1);
  check('shell_denied', denied);
  check('shell_required_failure', failed);
  check('shell_changed_after_check', allowed);
  assert.throws(() => check('shell_denied', allowed));
  assert.throws(() => check('shell_denied', { ...denied, status: 'error' }));
  assert.throws(() => check('shell_required_failure', { ...failed, status: 'ok' }));
  assert.throws(() => check('shell_denied', { ...denied, call: { step_id: 'other' } }));
  assert.throws(() => check('shell_required_failure', { ...failed, failure_action: 'report' }));
  assert.throws(() => check('shell_required_failure', failed, { name: 'tool.after' }), /Post/);
});

test('short policy correlates distinct AW and model IDs without accepting replay', () => {
  const command = 'python3 /case/produce.py';
  const native = { session_id: 'session', tool_use_id: 'call_1',
    tool_input: { command }, tool_response: { stdout: 'original' } };
  const call = (id, cmd, content) => ({ request: { operation: 'post_tool',
    attribution: { session_id: 'session', tool_use_id: id },
    input: { command: cmd, tool_name: 'bash', content } } });
  const first = call('aw-1', command, 'original');
  const marker = call('aw-2', 'touch /case/second-tool', '');
  assert.equal(compressionCall([marker, first], native, command), first);
  assert.throws(() => compressionCall([marker], native, command));
  assert.throws(() => compressionCall([first, call('aw-3', command, 'original')], native, command));
  assert.throws(() => compressionCall([first, call('aw-1', 'other', '')], native, command));
  assert.throws(() => compressionCall([first], { ...native, session_id: 'other' }, command));
  assert.throws(() => compressionCall([call('aw-1', command, 'wrong')], native, command));
});

test('failed result evidence requires model text and the final error envelope', () => {
  const sentinel = 'AW_NATIVE_POST_RESULT';
  const tool = { type: 'tool_use', input: { command: `printf ${sentinel}` } };
  const messages = [{ type: 'assistant', message: { content: [tool] } }];
  const delivered = { is_error: true, content: sentinel };
  assert.equal(modelText(messages), '');
  assert.throws(() => failedDelivery(delivered, messages, sentinel), /model text/);
  messages[0].message.content.push({ type: 'text', text: sentinel });
  failedDelivery(delivered, messages, sentinel);
  for (const value of [undefined, {}, { is_error: false }, { is_error: 'true' }]) {
    assert.throws(() => failedDelivery(value, messages, sentinel));
  }
  assert.throws(() => failedDelivery({ is_error: true, content: 'lost' }, messages, sentinel), /checked stderr/);
  messages[0].message.content.pop();
  messages.push({ type: 'result', result: sentinel });
  failedDelivery(delivered, messages, sentinel);
});
