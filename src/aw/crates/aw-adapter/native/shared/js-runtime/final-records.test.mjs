import assert from 'node:assert/strict';
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { finalRecords, readFinalRecords } from './final-records.mjs';

function fixture(t) {
  const root = fs.mkdtempSync(join(tmpdir(), 'aw-final-records-'));
  const name = 'claude';
  const path = join(root, `${name}-final-records.json`);
  const temporary = join(root, `${name}-final-records.tmp`);
  const writer = finalRecords(root, name, true);
  const read = options => readFinalRecords(root, name, true, options);
  const records = { stable: { tool_input: { command: 'true' } } };
  writer.publish(records);
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
    writer.close();
    fs.rmSync(root, { recursive: true, force: true });
  });
  return { path, temporary, writer, read, records };
}

test('publication retains the old fd only when existing values are unchanged', t => {
  const { path, temporary, writer, read, records } = fixture(t);
  let expected = records;
  const open = fs.openSync;
  const opens = t.mock.method(fs, 'openSync', (name, flags, ...args) => {
    if (name === temporary && flags === 'w') assert.deepEqual(read(), expected);
    return open(name, flags, ...args);
  });
  syncBuiltinESMExports();
  const old = JSON.parse(fs.readFileSync(path, 'utf8'));
  writer.publish({ ...records, other: {} });
  assert.throws(() => fs.fstatSync(old.fd), { code: 'EBADF' });
  // Mutating the caller's nested object must not mutate the last published copy.
  records.stable.tool_input.command = 'false';
  expected = {};
  writer.publish({ ...records, other: {} });
  writer.publish({ ...records, stable: { ...records.stable, ambiguous: true }, other: {} });
  writer.publish({ other: {} });
  assert.equal(opens.mock.calls.filter(call => call.arguments[0] === temporary && call.arguments[1] === 'w').length, 4);
  assert.deepEqual(read(), { other: {} });
});

test('failed additions revoke the old fd and clean up any opened temporary snapshot', t => {
  const { temporary, writer, read, records } = fixture(t);
  const next = { ...records, other: {} };
  fs.mkdirSync(temporary);
  assert.throws(() => writer.publish(next), { code: 'EISDIR' });
  assert.deepEqual(read(), {});
  fs.rmdirSync(temporary);
  writer.publish(records);

  const failure = new Error('rename failed');
  let pending;
  const rename = t.mock.method(fs, 'renameSync', () => {
    assert.deepEqual(read(), records);
    pending = JSON.parse(fs.readFileSync(temporary, 'utf8'));
    throw failure;
  });
  syncBuiltinESMExports();
  assert.throws(() => writer.publish(next), error => error === failure);
  assert.throws(() => fs.fstatSync(pending.fd), { code: 'EBADF' });
  assert.equal(fs.existsSync(temporary), false);
  assert.deepEqual(read(), {});
  rename.mock.restore();
  syncBuiltinESMExports();
  writer.publish(next);
  assert.deepEqual(read(), next);
});

for (const scenario of ['replaced', 'revoked', 'missing', 'attempt limit', 'deadline', 'aborted']) {
  test(`reader handles ${scenario} at descriptor validation`, t => {
    const { path, writer, read, records } = fixture(t);
    const controller = new AbortController();
    const reason = new Error('cancelled');
    const stat = fs.statSync;
    let validations = 0;
    let reads = 0;
    const open = fs.openSync;
    t.mock.method(fs, 'openSync', (name, flags, ...args) => {
      if (name === path && flags === 'r') reads++;
      return open(name, flags, ...args);
    });
    t.mock.method(fs, 'statSync', (name, options) => {
      if (name.startsWith(`/proc/${process.pid}/fd/`)) {
        validations++;
        if (scenario === 'revoked' || scenario === 'missing') {
          writer.close();
          if (scenario === 'missing') fs.unlinkSync(path);
        } else if (validations === 1 || scenario === 'attempt limit') {
          writer.publish({ ...records, generation: { number: validations } });
          if (scenario === 'aborted') controller.abort(reason);
        }
      }
      return stat(name, options);
    });
    syncBuiltinESMExports();
    const options = { signal: controller.signal, maxAttempts: 3, deadlineMs: scenario === 'deadline' ? 0 : 1000 };
    if (scenario === 'aborted') {
      assert.throws(() => read(options), error => error === reason);
      assert.throws(() => read(options), error => error === reason);
    } else {
      assert.deepEqual(read(options), scenario === 'replaced' ?
        { ...records, generation: { number: 1 } } : {});
    }
    assert.equal(validations, scenario === 'replaced' ? 2 : scenario === 'attempt limit' ? 3 : 1);
    assert.equal(reads, validations);
  });
}
