import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { once } from "node:events";
import {
  closeSync, mkdtempSync, openSync, readFileSync, readlinkSync, rmSync, writeFileSync,
} from "node:fs";
import { createRequire, Module } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test, { mock } from "node:test";
import { setImmediate } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { openOptionalSightSessionWriterSync as open } from "../src/tid-carrier.mjs";
import { isMainThread, Worker, workerData } from "node:worker_threads";

function environment(t, values) {
  const original = process.env;
  const clean = Object.fromEntries(Object.entries(original).filter(([key]) => !key.startsWith("AW_SIGHT_CARRIER_")));
  process.env = { ...clean, ...values };
  t.after(() => { process.env = original; });
}

if (isMainThread) test("disabled workers skip endpoint discovery and the optional addon", t => {
  environment(t, { AW_SIGHT_CARRIER_SOCKET: "relative" });
  assert.equal(open(), null);
  assert.equal(open({ awInstanceId: "worker" }), null);
  assert.equal(open({ enabled: false, fd: 1 }), null);
  process.env.AW_SIGHT_CARRIER_ENABLED = "1";
  assert.equal(open({ enabled: false }), null);
  const invalid = { code: "tid_carrier_invalid_call" };
  const options = { peerUid: 0, awInstanceId: "worker", socketPath: "/unused" };
  for (const extra of [{ socketPath: "relative" }, { fd: 0 }, { peerUid: true },
    { peerUid: -1 }, { peerUid: 0xffffffff }, { timeoutMs: 0 }])
    assert.throws(() => open({ ...options, ...extra }), invalid);
  for (const extra of [{ awInstanceId: " " }, { awInstanceId: "x\n" },
    { registrationId: "" }, { instanceKey: randomUUID() + "\n" }])
    assert.throws(() => open({ ...options, ...extra }), { code: "tid_carrier_binding_mismatch" });
  for (const value of ["", " 1", "+2", "1.5", "0xA", "4294967295"]) {
    process.env.AW_SIGHT_CARRIER_PEER_UID = value;
    assert.throws(() => open({ awInstanceId: "worker", socketPath: "/unused" }), invalid);
  }
});

if (isMainThread) test("undefined deployment settings never select the addon", t => {
  environment(t, { AW_SIGHT_CARRIER_PEER_UID: "0" });
  const require = t.mock.method(Module.prototype, "require");
  for (const flag of [undefined, "0"]) {
    if (flag !== undefined) process.env.AW_SIGHT_CARRIER_ENABLED = flag;
    for (const key of ["enabled", "task", "awInstanceId", "socketPath", "peerUid",
      "registrationId", "instanceKey", "timeoutMs", "fd", "handoff"]) {
      assert.equal(open({ awInstanceId: "root", [key]: undefined }), null, key);
    }
    for (const options of [{ timeoutMs: 0 }, { socketPath: "" }, { peerUid: null }])
      assert.throws(() => open({ awInstanceId: "root", ...options }), { code: "tid_carrier_invalid_call" });
  }
  assert.equal(require.mock.callCount(), 0);
});

function check(file, key) {
  const tid = Number(readlinkSync("/proc/thread-self").split("/").at(-1));
  const offset = (tid % 1024) * 64;
  const row = readFileSync(file).subarray(offset, offset + 64);
  assert.equal(row.readBigUInt64LE() % 2n, 0n);
  const expected = Buffer.alloc(56);
  if (key !== undefined) {
    expected.writeBigUInt64LE(BigInt(process.pid) * 2n ** 32n + BigInt(tid));
    createHash("sha256").update("agentsight/session-carrier/v3\0").update(key).digest().copy(expected, 8);
    expected.writeUInt32LE(1, 40);
    expected.writeUInt32LE(1, 44);
  }
  assert.deepEqual(row.subarray(8), expected);
}

function build(root) {
  const dist = join(root, "dist");
  const script = join(import.meta.dirname, "../scripts/build.mjs");
  execFileSync(process.execPath, [script, dist], { timeout: 5000 });
  execFileSync("cc", [
    "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
    "-I" + join(dirname(process.execPath), "../include/node"), "-I/usr/include/node",
    "tid-carrier.c", "-o", "tid-carrier.node",
  ], { cwd: dist, timeout: 10000 });
  return dist;
}

async function loadSdk(dist, t) {
  const load = name => import(pathToFileURL(join(dist, name)));
  const { openOptionalSightSessionWriterSync } = await load("tid-carrier.mjs");
  const { Instance } = await load("client.mjs");
  // Keep the production transport, receipt and native writes. Substitute only
  // the launcher's anonymous map with a private file for this unprivileged test.
  const native = createRequire(import.meta.url)(join(dist, "tid-carrier.node"));
  const arch = Object.getOwnPropertyDescriptor(process, "arch");
  Object.defineProperty(process, "arch", { value: "x64" });
  t?.after(() => Object.defineProperty(process, "arch", arch));
  const map = native.sightV3;
  const mapped = (t?.mock ?? mock).method(native, "sightV3", (fd, testFile) => {
    assert.equal(testFile, false);
    return map(fd, true);
  });
  return { openOptionalSightSessionWriterSync, Instance, mapped };
}

if (isMainThread) test("one v3 delivery serves concurrent admitted sessions", {
  timeout: 25000,
}, async t => {
  const root = mkdtempSync(join(tmpdir(), "aw-bind-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const dist = build(root);
  const { openOptionalSightSessionWriterSync, Instance, mapped } = await loadSdk(dist, t);
  const { policyFixture, toolRoutes } = await import("./profile-fixture.mjs");
  const service = await policyFixture(t, root, toolRoutes);
  const instance = new Instance({
    endpoint: service.endpoint, target: "app", availability: "required", install: () => true,
    capabilities: {
      adapter: "sdk", version: "aw-hook-source/v1", entrypoint: "application",
      events: { "tool.before": ["observe", "replace_input"], "tool.after": ["observe", "replace_result"] },
    },
  });
  await instance.connect();
  t.after(() => instance.close());
  const a = await instance.task();
  const b = await instance.task();
  const file = join(root, "table");
  writeFileSync(file, Buffer.alloc(65536), { mode: 0o600 });
  const registrationId = randomUUID(), instanceKey = randomUUID();
  const handoff = [3, 1024, 64, { registration_id: registrationId, instance_key: instanceKey, carrier_abi: 3 }];
  const socketPath = join(root, "sight");
  environment(t, {
    AW_SIGHT_CARRIER_ENABLED: "1", AW_SIGHT_CARRIER_SOCKET: socketPath,
    AW_SIGHT_CARRIER_REGISTRATION_ID: registrationId, AW_SIGHT_CARRIER_INSTANCE_KEY: instanceKey,
    AW_SIGHT_CARRIER_PEER_UID: String(process.geteuid()), AW_SIGHT_CARRIER_AW_INSTANCE_ID: "parent",
  });
  const mismatch = { code: "tid_carrier_binding_mismatch" };
  const connect = options => openOptionalSightSessionWriterSync({ task: a, ...options });
  assert.throws(() => connect({ awInstanceId: "different" }), mismatch);

  const server = spawn("python3", ["-c", SENDER, socketPath, file, JSON.stringify(handoff)],
    { timeout: 10000, stdio: ["ignore", "pipe", "inherit"] });
  const exit = once(server, "exit");
  t.after(() => server.kill());
  await once(server.stdout, "data", { signal: AbortSignal.timeout(5000) });
  assert.throws(() => connect({ peerUid: process.geteuid() + 1 }), mismatch);
  assert.throws(() => connect({ instanceKey: randomUUID() }), mismatch);
  assert.throws(() => connect({ registrationId: randomUUID() }), mismatch);
  assert.equal(mapped.mock.callCount(), 0);
  const writer = connect();
  t.after(writer.close);
  assert.deepEqual(await exit, [0, null]);
  assert.throws(() => connect(), { code: "tid_carrier_handoff_failed" });
  const first = writer.bindSession(a, "文é ");
  const second = writer.bindSession(b, "文e\u0301");
  const manual = { instanceId: "parent", sessionKey: "manual" };
  const collision = { code: "tid_carrier_slot_collision" };
  writer(manual);
  await assert.rejects(first.run(assert.fail), collision);
  check(file, "manual");
  writer(null);
  await first.run(() => {
    assert.throws(() => writer(manual), collision);
    assert.throws(() => writer(null), collision);
    check(file, "文é ");
  });
  check(file);
  const expired = { code: "tid_carrier_session_unacknowledged" };
  const dispatch = async (task, session, key, binding) => {
    const call = { session_id: session, call_id: session, name: "read", input: { command: "raw:read" } };
    const before = await task.emit("tool.before", call);
    assert.equal(before.updated_input.command, "safe:read");
    check(file);
    const result = await binding.run(async () => {
      check(file, key);
      await setImmediate();
      check(file, key);
      await assert.rejects(second.run(async () => {
        await setImmediate();
        check(file, "文e\u0301");
        throw Error("tool");
      }), /tool/);
      check(file, key);
      return "replace";
    });
    check(file);
    const after = await task.emit("tool.after", { ...call, result });
    assert.equal(after.replaced_result, "clean");
  };
  await Promise.all([dispatch(a, "one", "文é ", first), dispatch(b, "two", "文e\u0301", second)]);
  for (const id of ["one", "two"])
    assert.deepEqual(service.events().filter(e => e.session_id === id).map(e => e.event),
      ["tool.before", "tool.after"]);

  const { promise, resolve } = Promise.withResolvers();
  let stale;
  const pending = first.run(async () => {
    stale = writer.bindCallback(assert.fail);
    await promise;
    check(file);
    assert.throws(stale, expired);
  });
  assert.throws(writer.close, { code: "tid_carrier_busy" });
  first.close();
  const before = readFileSync(file);
  resolve();
  await assert.rejects(pending, expired);
  await assert.rejects(first.run(assert.fail), expired);
  assert.throws(stale, expired);
  assert.deepEqual(readFileSync(file), before);
  const retired = writer.bindSession(a, "new");
  await a.close();
  await assert.rejects(retired.run(assert.fail), expired);
  assert.deepEqual(readFileSync(file), before);
  await second.run(() => check(file, "文e\u0301"));
  check(file);
  second.close();
  writer.close();

  const fd = openSync(file, "r+");
  try {
    const adopt = options => openOptionalSightSessionWriterSync({ task: b, fd, handoff, ...options });
    assert.throws(() => adopt({ instanceKey: randomUUID() }), mismatch);
    const inherited = adopt();
    try {
      inherited.runToolSync(b, "B", () => check(file, "B"));
    } finally {
      inherited.close();
    }
    assert.throws(() => inherited.runToolSync(b, "B", assert.fail), { code: "tid_carrier_closed" });
  } finally {
    closeSync(fd);
  }
  const ctrl = new AbortController();
  const c = await instance.task({ signal: ctrl.signal });
  const extraFd = openSync(file, "r+");
  try {
    const next = openOptionalSightSessionWriterSync({ task: c, fd: extraFd, handoff });
    try {
      const binding = next.bindSession(c, "C");
      const pending = binding.run(async () => {
        check(file, "C");
        await setImmediate();
        check(file);
      });
      ctrl.abort();
      await assert.rejects(pending, { name: "AbortError" });
      await assert.rejects(binding.run(assert.fail), { name: "AbortError" });
      next.runToolSync(b, "B", () => check(file, "B"));
      const d = await instance.task();
      const abort = new AbortController();
      const outer = await instance.task({ signal: abort.signal });
      next.runToolSync(outer, "outer", () => {
        next.runToolSync(d, "inner", () => abort.abort());
        check(file);
      });
      check(file);
      await d.close();
      await outer.close();
    } finally {
      next.close();
    }
    const worker = new Worker(new URL(import.meta.url), {
      workerData: { dist, file, fd: extraFd, handoff, endpoint: service.endpoint },
    });
    t.after(() => worker.terminate());
    assert.deepEqual(await once(worker, "exit"), [0]);
  } finally {
    closeSync(extraFd);
  }
  await c.close();
  await b.close();
  await instance.close();
  check(file);
});

const SENDER = `
import json, socket, sys
path, table, packet = sys.argv[1:]
with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, open(table, "r+b") as file:
    server.bind(path)
    server.listen()
    server.settimeout(5)
    print("ready", flush=True)
    for attempt in range(4):
        with server.accept()[0] as peer:
            peer.settimeout(5)
            if attempt:
                socket.send_fds(peer, [packet.encode()], [file.fileno()])
            ack = peer.recv(4096)
            if attempt == 3:
                assert json.loads(ack) == dict(carrier_abi=3, registration_id=json.loads(packet)[3]["registration_id"])
            else:
                assert ack == b""
`;

if (!isMainThread) {
  const { dist, file, fd, handoff, endpoint } = workerData;
  const { openOptionalSightSessionWriterSync, Instance } = await loadSdk(dist);
  const instance = new Instance({
    endpoint, target: "app", availability: "required", install: () => true,
    capabilities: { adapter: "sdk", version: "aw-hook-source/v1", entrypoint: "application", events: {} },
  });
  await instance.connect();
  try {
    const a = await instance.task();
    const b = await instance.task();
    const writer = openOptionalSightSessionWriterSync({
      task: a, fd, handoff, registrationId: handoff[3].registration_id,
    });
    try {
      assert.notEqual(Number(readlinkSync("/proc/thread-self").split("/").at(-1)), process.pid);
      const one = writer.bindSession(a, "A");
      const two = writer.bindSession(b, "B");
      await Promise.all([one.run(async () => {
        check(file, "A");
        await setImmediate();
        check(file, "A");
      }), two.run(() => check(file, "B"))]);
      check(file);
      one.close();
      await assert.rejects(one.run(assert.fail), { code: "tid_carrier_session_unacknowledged" });
      await two.run(() => check(file, "B"));
      check(file);
    } finally {
      writer.close();
    }
  } finally {
    await instance.close();
  }
}
