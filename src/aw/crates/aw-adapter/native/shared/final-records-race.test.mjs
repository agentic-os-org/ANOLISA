import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { readFinalRecords } from './js-runtime/final-records.mjs';

const moduleUrl = new URL('./js-runtime/final-records.mjs', import.meta.url);
const pythonModule = fileURLToPath(new URL('../claude-sdk/', import.meta.url));
const publications = 200;
const reads = 700;

const jsWriter = `
  import fs from 'node:fs';
  import { syncBuiltinESMExports } from 'node:module';
  import { createInterface } from 'node:readline';
  import { setTimeout as delay } from 'node:timers/promises';
  import { finalRecords } from ${JSON.stringify(moduleUrl.href)};
  const [root, name, count] = process.argv.slice(1);
  const store = finalRecords(root, name, true);
  const records = { 'call-0': { tool_name: 'Bash' } };
  store.publish(records);
  console.log('ready');
  for await (const command of createInterface({ input: process.stdin })) {
    if (command === 'pause') {
      const rename = fs.renameSync;
      fs.renameSync = (...args) => {
        fs.writeSync(1, 'before rename\\n');
        process.kill(process.pid, 'SIGSTOP');
        return rename(...args);
      };
      syncBuiltinESMExports();
      store.publish({ ...records, other: {} });
      break;
    }
    if (command !== 'publish') break;
    for (let i = 1; i <= Number(count); i++) {
      await delay(1);
      records['call-' + i] = { tool_name: 'Bash' };
      store.publish(records);
    }
    console.log('published');
  }
  store.close();
`;

const pythonWriter = `
import os
import signal
import sys
import time
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(pythonModule)})
from aw_final import FinalGate

root, _, count = sys.argv[1:]
store = FinalGate({"ready_path": str(Path(root) / "ready")})
records = {"call-0": {"tool_name": "Bash"}}
if count == "deep":
    tool_input = None
    for i in range(450):
        tool_input = {"value": [tool_input]}
    store.record({"tool_use_id": "deep", "tool_name": "Example", "tool_input": tool_input})
else:
    store._publish(records)
print("ready")
for command in sys.stdin:
    if command.strip() == "pause":
        replace = Path.replace

        def pause_before_rename(path, destination):
            print("before rename")
            os.kill(os.getpid(), signal.SIGSTOP)
            return replace(path, destination)

        Path.replace = pause_before_rename
        store._publish({**records, "other": {}})
        break
    if command.strip() == "append":
        store.record({"tool_use_id": "call-1", "tool_name": "Bash", "tool_input": {"command": "true"}})
        print("published")
        continue
    if command.strip() != "publish":
        break
    for i in range(1, int(count) + 1):
        time.sleep(0.001)
        records[f"call-{i}"] = {"tool_name": "Bash"}
        store._publish(records)
    print("published")
store.close()
`;

function startWriter(t, name, python, count = publications) {
  const root = mkdtempSync(join(tmpdir(), 'aw-final-records-'));
  const [executable, args] = python ? ['python3', ['-B', '-u', '-c', pythonWriter]] :
    [process.execPath, ['--input-type=module', '-e', jsWriter]];
  const writer = spawn(executable, [...args, root, name, String(count)]);
  const exited = once(writer, 'close');
  const lines = createInterface({ input: writer.stdout })[Symbol.asyncIterator]();
  writer.stderr.pipe(process.stderr);
  t.after(async () => {
    writer.kill('SIGKILL');
    try { await exited; }
    finally { rmSync(root, { recursive: true, force: true }); }
  });
  return { writer, exited, lines, read: () => readFinalRecords(root, name, true) };
}

test('Claude Python can append an identity after a deeply nested tool input', { timeout: 5000 }, async t => {
  const { writer, lines, read } = startWriter(t, 'claude', true, 'deep');
  assert.equal((await lines.next()).value, 'ready');
  const before = await read();
  assert.ok(before.deep);
  writer.stdin.write('append\n');
  assert.equal((await lines.next()).value, 'published');
  const after = await read();
  assert.deepEqual(after.deep, before.deep);
  assert.equal(after['call-1'].tool_name, 'Bash');
});

for (const [sdk, name, python] of [
  ['Claude TypeScript', 'claude', false], ['Qoder SDK', 'qoder', false],
  ['Claude Python', 'claude', true],
]) {
  test(`${sdk}: unrelated publications keep the stable identity readable`, { timeout: 10000 }, async t => {
    const { writer, lines, read } = startWriter(t, name, python);
    assert.equal((await lines.next()).value, 'ready');
    assert.deepEqual((await read())['call-0'], { tool_name: 'Bash' });
    writer.stdin.write('publish\n');
    let empty = 0, sawIntermediate = false;
    for (let i = 0; i < reads; i++) {
      const records = await read();
      const count = Object.keys(records).length;
      sawIntermediate ||= count > 1 && count <= publications;
      if (!records['call-0']) empty++;
      else assert.deepEqual(records['call-0'], { tool_name: 'Bash' });
      await delay(1, undefined, { signal: t.signal });
    }
    assert.equal((await lines.next()).value, 'published');
    const final = await read();
    assert.equal(Object.keys(final).length, publications + 1);
    assert.deepEqual(final['call-0'], { tool_name: 'Bash' });
    t.diagnostic(`${empty}/${reads} empty reads during ${publications} publications`);
    assert.equal(sawIntermediate, true);
    assert.equal(empty, 0);
  });

  test(`${sdk}: pause before rename preserves the old snapshot until writer death`, { timeout: 5000 }, async t => {
    const { writer, exited, lines, read } = startWriter(t, name, python);
    assert.equal((await lines.next()).value, 'ready');
    writer.stdin.write('pause\n');
    assert.equal((await lines.next()).value, 'before rename');
    while (!/^State:\s+T/m.test(readFileSync(`/proc/${writer.pid}/status`, 'utf8'))) {
      await delay(1, undefined, { signal: t.signal });
    }
    assert.deepEqual(await read(), { 'call-0': { tool_name: 'Bash' } });
    assert.equal(writer.kill('SIGKILL'), true);
    assert.deepEqual(await exited, [null, 'SIGKILL']);
    assert.deepEqual(await read(), {});
  });
}
