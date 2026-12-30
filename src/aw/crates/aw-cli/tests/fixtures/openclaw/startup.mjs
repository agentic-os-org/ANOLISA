import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { chmodSync, closeSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, rmSync, symlinkSync, writeFileSync, writeSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const preload = fileURLToPath(new URL('../../../../aw-adapter/native/openclaw/startup.mjs', import.meta.url));

function fixture(t, { fail = false, releaseFail = false, stall = false, nativeCode = "", command, environment = {} } = {}) {
  const root = mkdtempSync(join(tmpdir(), 'aw-openclaw-startup-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const overlay = join(root, 'overlay.json');
  const state = join(root, 'state');
  const assets = join(root, 'native-assets');
  const binding = join(assets, 'binding.json');
  mkdirSync(state);
  writeFileSync(overlay, JSON.stringify({ plugins: { entries: { 'aw-native-hooks': {
    enabled: true, config: { binding, ready: { token: 'test' } },
  } } } }), { mode: 0o600 });
  const entry = join(root, 'openclaw.mjs');
  const reply = { instance_id: 'test-instance', binding, command: command?.({ entry, root }) ??
    { program: process.execPath, args: [entry, 'gateway', 'run'] }, environment: {
    OPENCLAW_CONFIG_PATH: overlay, OPENCLAW_STATE_DIR: state, OPENCLAW_CONFIG_READONLY: '1', ...(typeof environment === 'function' ? environment({ root }) : environment),
  } };
  const binary = join(root, 'aw');
  writeFileSync(binary, `#!${process.execPath}\n` +
    `import {mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';\n` +
    `const root = ${JSON.stringify(root)};\n` +
    `if (process.argv[3] === 'release') {\n` +
    `  const prepared = JSON.parse(readFileSync(root + '/prepare.json'));\n` +
    `  process.kill(prepared.owner, 0);\n` +
    `  const record = {args: process.argv.slice(2), owner: process.ppid, pid: process.pid};\n` +
    `  writeFileSync(root + '/release.jsonl', JSON.stringify(record) + '\\n', {flag: 'a'});\n` +
    `  if (${stall}) { process.on('SIGTERM', () => {}); await new Promise(resolve => setTimeout(resolve, 22000)); }\n` +
    `  if (${releaseFail}) process.exit(1);\n` +
    `  rmSync(${JSON.stringify(assets)}, {recursive: true});\n` +
    `} else {\n` +
    `  writeFileSync(root + '/prepare.json', JSON.stringify({args: process.argv.slice(2), owner: process.ppid}));\n` +
    `  if (${fail}) process.exit(1);\n` +
    `  mkdirSync(${JSON.stringify(assets)});\n` +
    `  writeFileSync(${JSON.stringify(binding)}, '{}');\n` +
    `  process.stdout.write(${JSON.stringify(JSON.stringify(reply))});\n` +
    `}`, { mode: 0o700 });
  const descriptor = join(root, 'bootstrap.json');
  writeFileSync(descriptor, JSON.stringify({ binary, config: join(root, 'aw.yaml'), agent: 'gateway',
    settings: join(root, 'user.json'), state_dir: state }), { mode: 0o600 });
  writeFileSync(entry, `#!${process.execPath}\nimport {writeFileSync} from 'node:fs';\nwriteFileSync(${JSON.stringify(join(root, 'native.json'))},JSON.stringify({pid:process.pid,config:process.env.OPENCLAW_CONFIG_PATH,bootstrap:process.env.AW_INSTANCE_BOOTSTRAP}));${nativeCode}`);
  const run = (args = ['gateway', 'run'], actualEntry = entry, launch = spawnSync) =>
    launch(process.execPath, ['--import', preload, actualEntry, ...args], {
      env: { ...process.env, AW_INSTANCE_BOOTSTRAP: descriptor }, encoding: 'utf8', timeout: stall ? 25000 : 10000,
    });
  const release = () => {
    const records = readFileSync(join(root, 'release.jsonl'), 'utf8').trim().split('\n');
    assert.equal(records.length, 1, 'expected exactly one release attempt');
    return JSON.parse(records[0]);
  };
  const runWithLog = () => {
    const log = join(root, 'stderr');
    const fd = openSync(log, 'w');
    try {
      writeSync(fd, 'native diagnostic\n');
      const result = run(undefined, undefined, (exe, args, options) =>
        spawnSync(exe, args, { ...options, stdio: ['ignore', 'pipe', fd] }));
      assert.equal(readFileSync(log, 'utf8'), 'native diagnostic\nAW native Gateway preparation cleanup failed\n');
      return result;
    } finally { closeSync(fd); }
  };
  return { root, run, runWithLog, descriptor, overlay, assets, binding, entry, release };
}

test('native Gateway retains its PID and prepares before main', t => {
  const f = fixture(t);
  const result = f.run();
  assert.equal(result.status, 0, result.stderr);
  const native = JSON.parse(readFileSync(join(f.root, 'native.json')));
  const prepare = JSON.parse(readFileSync(join(f.root, 'prepare.json')));
  assert.equal(native.pid, prepare.owner);
  assert.equal(native.config, f.overlay);
  assert.equal(native.bootstrap, undefined);
  assert.deepEqual(prepare.args.slice(0, 2), ['instance', 'prepare']);
  const release = f.release();
  assert.deepEqual(release.args, ['instance', 'release', '--binding', f.binding]);
  assert.equal(release.owner, native.pid);
  assert.equal(existsSync(f.assets), false);
});

test('bootstrap failure aborts before native main', t => {
  const f = fixture(t, { fail: true });
  const result = f.run();
  assert.equal(result.status, 1);
  assert.match(result.stderr, /preparation failed before startup/);
  assert.equal(existsSync(join(f.root, 'release.jsonl')), false);
  assert.equal(existsSync(join(f.root, 'native.json')), false);
});

test('unsafe descriptors and overlays abort before native main', t => {
  const f = fixture(t);
  chmodSync(f.descriptor, 0o644);
  assert.notEqual(f.run().status, 0);
  chmodSync(f.descriptor, 0o600);
  chmodSync(f.overlay, 0o644);
  assert.notEqual(f.run().status, 0);
  assert.equal(existsSync(join(f.root, 'native.json')), false);
});

test('version probes remain inert and do not recursively register', t => {
  const f = fixture(t);
  assert.equal(f.run(['--version']).status, 0);
  assert.equal(existsSync(join(f.root, 'prepare.json')), false);
});


test('native arguments must match the prepared launch before main', t => {
  const f = fixture(t);
  assert.notEqual(f.run(['gateway', 'run', '--port', '12345']).status, 0);
  assert.equal(existsSync(join(f.root, 'native.json')), false);
});


test('native exit and exception preserve failure while releasing prepared assets', t => {
  for (const [nativeCode, expected] of [["process.exit(7);", 7], ["throw new Error('native failure');", 1]]) {
    const f = fixture(t, { nativeCode });
    const result = f.run();
    assert.equal(result.status, expected, result.stderr);
    assert.equal(existsSync(f.assets), false);
    assert.equal(f.release().owner, JSON.parse(readFileSync(join(f.root, 'native.json'))).pid);
  }
});

test('post-prepare validation failure releases before native dispatch', t => {
  const f = fixture(t);
  chmodSync(f.overlay, 0o644);
  const result = f.run();
  assert.equal(result.status, 1);
  assert.match(result.stderr, /private bounded regular file/);
  assert.equal(existsSync(join(f.root, 'native.json')), false);
  assert.equal(existsSync(f.assets), false);
  assert.equal(f.release().owner, JSON.parse(readFileSync(join(f.root, 'prepare.json'))).owner);
});

test('cleanup failure warns and preserves the native exit status', t => {
  for (const [nativeCode, expected] of [["", 0], ["process.exit(7);", 7]]) {
    const f = fixture(t, { releaseFail: true, nativeCode });
    const baseline = spawnSync(process.execPath, [f.entry, 'gateway', 'run'], { timeout: 10000 });
    assert.equal(baseline.status, expected);
    const result = f.runWithLog();
    assert.equal(result.status, baseline.status);
    assert.equal(f.release().owner, JSON.parse(readFileSync(join(f.root, 'native.json'))).pid);
    assert.equal(existsSync(f.assets), true);
  }
});

test('a stalled release is reaped even when it ignores SIGTERM', t => {
  const f = fixture(t, { stall: true });
  const result = f.runWithLog();
  assert.equal(result.status, 0);
  assert.equal(existsSync(`/proc/${f.release().pid}`), false);
  assert.equal(existsSync(f.assets), true);
});

test('cleanup never waits for a full stderr pipe or changes its flags', t => {
  // Node child_process uses socket pairs. Inherit a real Linux pipe with an idle reader.
  const probe = `
import fcntl, os, subprocess, sys
r, w = os.pipe()
flags = fcntl.fcntl(w, fcntl.F_GETFL)
assert not flags & os.O_NONBLOCK
if sys.argv[1] == 'full':
    size = fcntl.fcntl(w, fcntl.F_GETPIPE_SZ)
    assert os.write(w, b'x' * size) == size
child = subprocess.run(sys.argv[2:], stderr=w, timeout=4)
assert fcntl.fcntl(w, fcntl.F_GETFL) == flags
os.close(w)
if sys.argv[1] == 'empty':
    assert os.read(r, 1024) == b'AW native Gateway preparation cleanup failed\\n'
sys.exit(child.returncode)
`;
  for (const [mode, expected] of [['full', 0], ['full', 7], ['empty', 0]]) {
    const f = fixture(t, { releaseFail: true, nativeCode: expected ? 'process.exit(7);' : '' });
    const result = f.run(undefined, undefined, (exe, args, options) =>
      spawnSync('/usr/bin/python3', ['-c', probe, mode, exe, ...args], options));
    assert.equal(result.status, expected, result.stderr);
    assert.equal(f.release().owner, JSON.parse(readFileSync(join(f.root, 'native.json'))).pid);
  }
});

test('a closed stderr pipe preserves native success through callback and cleanup failures', async t => {
  const hooks = new URL('../../../../aw-adapter/native/openclaw/hooks.mjs', import.meta.url);
  const client = fileURLToPath(new URL('./client.mjs', import.meta.url));
  const f = fixture(t, { releaseFail: true, nativeCode: `
    import { register } from '${hooks}';
    import { writeSync } from 'node:fs';
    import assert from 'node:assert/strict';
    for await (const chunk of process.stdin) {}
    assert.throws(() => writeSync(2, 'probe'), { code: 'EPIPE' });
    const callbacks = new Map();
    register({ on: (name, callback) => callbacks.set(name, callback), pluginConfig: {
      binary: ${JSON.stringify(client)}, binding: import.meta.dirname,
      ready: { path: 'unused', token: 'test' },
      hooks: { before: [{ step: 'error', onError: 'report', budgetMs: 1000 }], after: [] },
    } });
    assert.equal(await callbacks.get('before_tool_call')({ toolName: 'read' }, {}), undefined);
  ` });
  const child = f.run(undefined, undefined, spawn);
  child.stderr.destroy();
  child.stdin.end();
  const [status] = await once(child, 'close');
  assert.equal(status, 0);
  assert.equal(JSON.parse(readFileSync(join(f.root, 'calls.jsonl'))).step, 'error');
  assert.equal(f.release().owner, child.pid);
});


test('equal arguments cannot substitute another interpreter or entry module', t => {
  const otherInterpreter = fixture(t, { command: ({ entry }) => ({
    program: '/bin/true', args: [entry, 'gateway', 'run'],
  }) });
  const otherModule = fixture(t, { command: ({ root }) => {
    const directory = join(root, 'other');
    mkdirSync(directory);
    const entry = join(directory, 'openclaw.mjs');
    writeFileSync(entry, 'throw new Error("unadmitted module");');
    return { program: process.execPath, args: [entry, 'gateway', 'run'] };
  } });
  for (const f of [otherInterpreter, otherModule]) {
    const result = f.run();
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /interpreter or module differs/);
    assert.equal(existsSync(join(f.root, 'native.json')), false);
    assert.equal(existsSync(f.assets), false);
    assert.deepEqual(f.release().args, ['instance', 'release', '--binding', f.binding]);
  }
});

test('canonical interpreter and module aliases retain the admitted command', t => {
  const f = fixture(t, { command: ({ entry, root }) => {
    const directory = join(root, 'aliases');
    mkdirSync(directory);
    const node = join(directory, 'node');
    const module = join(directory, 'openclaw.mjs');
    symlinkSync(process.execPath, node);
    symlinkSync(entry, module);
    return { program: node, args: [module, 'gateway', 'run'] };
  } });
  assert.equal(f.run().status, 0);
  assert.equal(existsSync(join(f.root, 'native.json')), true);
  assert.equal(existsSync(f.assets), false);
});

test('npm entry symlinks are supported and opaque wrappers fail before overlay adoption', t => {
  const f = fixture(t, { command: ({ entry, root }) => {
    const bin = join(root, 'openclaw');
    symlinkSync(entry, bin);
    return { program: bin, args: ['gateway', 'run'] };
  } });
  writeFileSync(f.entry, readFileSync(f.entry, 'utf8').replace(`#!${process.execPath}`, '#!/usr/bin/env node'));
  const result = f.run(['gateway', 'run'], join(f.root, 'openclaw'));
  assert.equal(result.status, 0, result.stderr);
  assert.equal(existsSync(join(f.root, 'native.json')), true);
  const wrapped = fixture(t, { command: ({ root }) => {
    const wrapper = join(root, 'openclaw');
    writeFileSync(wrapper, '#!/bin/sh\nexec node /different/openclaw.mjs "$@"\n');
    return { program: wrapper, args: ['gateway', 'run'] };
  } });
  assert.notEqual(wrapped.run().status, 0);
  assert.equal(existsSync(join(wrapped.root, 'native.json')), false);
  assert.equal(existsSync(wrapped.assets), false);
});


test('direct shebang entry must retain the admitted Node interpreter', t => {
  const f = fixture(t, { environment: ({ root }) => ({ PATH: root }), command: ({ entry, root }) => {
    symlinkSync('/bin/true', join(root, 'node'));
    return { program: entry, args: ['gateway', 'run'] };
  } });
  writeFileSync(f.entry, readFileSync(f.entry, 'utf8').replace(`#!${process.execPath}`, '#!/usr/bin/env node'));
  const result = f.run();
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /interpreter differs/);
  assert.equal(existsSync(join(f.root, 'native.json')), false);
  assert.equal(existsSync(f.assets), false);
});
