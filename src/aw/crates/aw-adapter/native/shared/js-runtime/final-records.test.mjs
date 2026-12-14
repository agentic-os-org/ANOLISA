import assert from 'node:assert/strict';
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { createToolGate, WITHHELD } from '../../claude-sdk/final-gate.mjs';
import { finalRecords, readFinalRecords } from './final-records.mjs';

function fixture(t, records = { stable: { tool_input: { command: 'true' } } }) {
  const root = fs.mkdtempSync(join(tmpdir(), 'aw-final-records-'));
  const name = 'claude';
  const path = join(root, `${name}-final-records.json`);
  const temporary = join(root, `${name}-final-records.tmp`);
  const writer = finalRecords(root, name, true);
  const read = options => readFinalRecords(root, name, true, options);
  writer.publish(records);
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
    writer.close();
    fs.rmSync(root, { recursive: true, force: true });
  });
  return { path, temporary, writer, read, records };
}

function liveAtPath(path) {
  const { pid, fd } = JSON.parse(fs.readFileSync(path, 'utf8'));
  const published = fs.statSync(path, { bigint: true });
  const live = fs.statSync(`/proc/${pid}/fd/${fd}`, { bigint: true, throwIfNoEntry: false });
  return live?.ino === published.ino && live.dev === published.dev;
}

test('publication retains the old fd only when existing values are unchanged', async t => {
  const { path, temporary, writer, read, records } = fixture(t);
  let expectedLive = true;
  const open = fs.openSync;
  const opens = t.mock.method(fs, 'openSync', (name, flags, ...args) => {
    if (name === temporary && flags === 'w') assert.equal(liveAtPath(path), expectedLive);
    return open(name, flags, ...args);
  });
  syncBuiltinESMExports();
  const old = JSON.parse(fs.readFileSync(path, 'utf8'));
  writer.publish({ ...records, other: {} });
  assert.throws(() => fs.fstatSync(old.fd), { code: 'EBADF' });
  // Mutating the caller's nested object must not mutate the last published copy.
  records.stable.tool_input.command = 'false';
  expectedLive = false;
  writer.publish({ ...records, other: {} });
  writer.publish({ ...records, stable: { ...records.stable, ambiguous: true }, other: {} });
  writer.publish({ other: {} });
  assert.equal(opens.mock.calls.filter(call => call.arguments[0] === temporary && call.arguments[1] === 'w').length, 4);
  assert.deepEqual(await read(), { other: {} });
});

test('appending after a deeply nested record keeps both records published', async t => {
  let input = {};
  for (let depth = 0; depth < 2500; depth++) input = { nested: input };
  const { path, temporary, writer, read, records } = fixture(t, { stable: { tool_input: input } });
  const open = fs.openSync;
  t.mock.method(fs, 'openSync', (name, flags, ...args) => {
    if (name === temporary && flags === 'w') assert.equal(liveAtPath(path), true);
    return open(name, flags, ...args);
  });
  syncBuiltinESMExports();
  const next = { ...records, other: { tool_input: { command: 'true' } } };
  writer.publish(next);
  assert.equal(JSON.stringify(await read()), JSON.stringify(next));
});

test('failed additions revoke the old fd and clean up any opened temporary snapshot', async t => {
  const { path, temporary, writer, read, records } = fixture(t);
  const next = { ...records, other: {} };
  fs.mkdirSync(temporary);
  assert.throws(() => writer.publish(next), { code: 'EISDIR' });
  assert.deepEqual(await read(), {});
  fs.rmdirSync(temporary);
  writer.publish(records);

  const failure = new Error('rename failed');
  let pending;
  const rename = t.mock.method(fs, 'renameSync', () => {
    assert.equal(liveAtPath(path), true);
    pending = JSON.parse(fs.readFileSync(temporary, 'utf8'));
    throw failure;
  });
  syncBuiltinESMExports();
  assert.throws(() => writer.publish(next), error => error === failure);
  assert.throws(() => fs.fstatSync(pending.fd), { code: 'EBADF' });
  assert.equal(fs.existsSync(temporary), false);
  assert.deepEqual(await read(), {});
  rename.mock.restore();
  syncBuiltinESMExports();
  writer.publish(next);
  assert.deepEqual(await read(), next);
});

test('publication failure revokes the old fd before closing the temporary fd', t => {
  const { path, temporary, writer, records } = fixture(t);
  const { fd: old } = JSON.parse(fs.readFileSync(path, 'utf8'));
  const failure = new Error('write failed');
  const close = fs.closeSync;
  let pending, oldLiveAtCleanup;
  t.mock.method(fs, 'writeFileSync', fd => {
    pending = fd;
    throw failure;
  });
  t.mock.method(fs, 'closeSync', fd => {
    if (fd === pending) oldLiveAtCleanup = fs.existsSync('/proc/self/fd/' + old);
    close(fd);
    throw Error('cleanup failed');
  });
  syncBuiltinESMExports();
  assert.throws(() => writer.publish({ ...records, other: {} }), error => error === failure);
  assert.equal(oldLiveAtCleanup, false);
  assert.throws(() => fs.fstatSync(pending), { code: 'EBADF' });
  assert.equal(fs.existsSync(temporary), false);
});

for (const scenario of ['replaced', 'revoked', 'missing', 'attempt limit', 'deadline', 'aborted']) {
  test(`reader handles ${scenario} at descriptor validation`, async t => {
    const { path, writer, read, records } = fixture(t);
    const controller = new AbortController();
    const reason = new Error('cancelled');
    const stat = fs.statSync;
    let validations = 0;
    let reads = 0;
    const open = fs.promises.open;
    t.mock.method(fs.promises, 'open', (name, flags, ...args) => {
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
      await assert.rejects(read(options), error => error === reason);
      await assert.rejects(read(options), error => error === reason);
    } else {
      assert.deepEqual(await read(options), scenario === 'replaced' ?
        { ...records, generation: { number: 1 } } : {});
    }
    assert.equal(validations, scenario === 'replaced' ? 2 : scenario === 'attempt limit' ? 3 : 1);
    assert.equal(reads, validations);
  });
}

test('a live read completes before the descriptor finishes closing', { timeout: 5000 }, async t => {
  const { read, records } = fixture(t);
  const open = fs.promises.open;
  const releaseClose = Promise.withResolvers();
  const closed = Promise.withResolvers();
  t.after(() => releaseClose.resolve());
  t.mock.method(fs.promises, 'open', async (...args) => {
    const snapshot = await open(...args);
    const close = snapshot.close;
    snapshot.close = async () => {
      await releaseClose.promise;
      await close();
      closed.resolve();
    };
    return snapshot;
  });
  assert.deepEqual(await read(), records);
  releaseClose.resolve();
  await closed.promise;
});

for (const cancel of [false, true]) {
  test(cancel ? 'abort interrupts a slow reopen' : 'the deadline interrupts a slow reopen',
    { timeout: 5000 }, async t => {
      const { writer, read, records } = fixture(t);
      const controller = new AbortController();
      const reason = new Error('cancelled during reopen');
      const open = fs.promises.open;
      const reopening = Promise.withResolvers();
      const releaseOpen = Promise.withResolvers();
      const closed = Promise.withResolvers();
      t.after(() => releaseOpen.resolve());
      let opens = 0;
      t.mock.method(fs.promises, 'open', async (...args) => {
        const snapshot = await open(...args);
        if (++opens === 1) {
          writer.publish({ ...records, other: {} });
        } else {
          reopening.resolve();
          await releaseOpen.promise;
          const close = snapshot.close;
          snapshot.close = async () => {
            await close();
            closed.resolve();
          };
        }
        return snapshot;
      });
      const budget = {};
      const pending = read({ signal: controller.signal, budget });
      await reopening.promise;
      if (cancel) {
        controller.abort(reason);
        await assert.rejects(pending, error => error === reason);
      } else {
        assert.deepEqual(await pending, {});
        assert.equal(budget.remainingMs, 0);
      }
      releaseOpen.resolve();
      await closed.promise;
      assert.equal(opens, 2);
    });
}

for (const limit of ['time', 'attempts']) {
  test(`separate reads share the request's retry ${limit} limit`, async t => {
    const { writer, read, records } = fixture(t);
    const open = fs.promises.open;
    let now = 100, opens = 0;
    const update = { ...records };
    t.mock.method(performance, 'now', () => now);
    t.mock.method(fs.promises, 'open', async (...args) => {
      const snapshot = await open(...args);
      opens++;
      if (opens === 1 || opens === 3) {
        if (opens === 1) now += 70; // The first read has not entered the retry sequence.
        update['addition-' + opens] = {};
        writer.publish(update);
      } else {
        now += 30;
      }
      return snapshot;
    });
    const options = { budget: {}, maxAttempts: limit === 'attempts' ? 2 : 8 };
    assert.deepEqual(await read(options), update);
    now += 200; // Time outside a read uses no budget.
    assert.deepEqual(await read(options), {});
    assert.equal(opens, limit === 'time' ? 4 : 3);
    assert.deepEqual(await read(options), update);
  });
}

test('slow Provider keeps post-Provider retries and revocation checks', async t => {
  const native = { session_id: 'session', tool_name: 'Bash', tool_input: { command: 'true' } };
  const body = JSON.stringify({ metadata: { user_id: '{"session_id":"session"}' }, messages: [
    { role: 'assistant', content: [{ type: 'tool_use', id: 'call', name: 'Bash', input: native.tool_input }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'call', content: 'protected' }] },
  ] });
  for (const revoke of [false, true]) {
    await t.test(revoke ? 'revoked' : 'additive replacement', async t => {
      const { writer, read, records } = fixture(t, { call: native });
      const open = fs.promises.open;
      let opens = 0;
      t.mock.method(fs.promises, 'open', async (...args) => {
        const snapshot = await open(...args);
        if (++opens === 2) {
          if (revoke) writer.close();
          else writer.publish({ ...records, other: {} });
        }
        return snapshot;
      });
      const gate = createToolGate((signal, budget) => read({ signal, budget }), async () => {
        await delay(70);
        return true;
      });
      const checked = JSON.parse(await gate(body));
      assert.equal(checked.messages[1].content[0].content, revoke ? WITHHELD : 'protected');
      assert.equal(opens, revoke ? 2 : 3);
    });
  }
});
