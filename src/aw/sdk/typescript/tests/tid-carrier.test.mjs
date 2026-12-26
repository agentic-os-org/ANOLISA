import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import {
  chmodSync, closeSync, cpSync, fstatSync, mkdtempSync, openSync, readFileSync,
  readdirSync, readlinkSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { isMainThread, parentPort, Worker, workerData } from "node:worker_threads";

const sdk = fileURLToPath(new URL("../", import.meta.url));

function build(root) {
  cpSync(join(sdk, "src"), root, { recursive: true });
  execFileSync("cc", [
    "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
    "-I" + join(dirname(process.execPath), "../include/node"),
    "-I/usr/include/node",
    "-I" + join(sdk, "../../../../providers/agent-sec-core/include"),
    "tid-carrier.c", "-o", "tid-carrier.node",
  ], { cwd: root, timeout: 15000 });
}

function nativeTid() {
  return Number(readlinkSync("/proc/thread-self").split("/").at(-1));
}

function checkMarker(bytes, tid, slot) {
  const entries = new BigUint64Array(Uint8Array.from(bytes).buffer);
  const index = tid % 1024 * 2;
  const owner = (BigInt(process.pid) << 32n) | BigInt(tid);
  assert.equal(entries[index], slot ? owner : 0n);
  assert.equal(entries[index + 1], slot ? (BigInt(slot) << 32n) | 1n : 0n);
  return slot;
}

async function fixture(root) {
  const { Instance, Task } = await import(pathToFileURL(join(root, "client.mjs")));
  const { TidCarrier } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
  const instance = new Instance({
    target: "app", capabilities: { adapter: "sdk" }, availability: "required",
    install: () => true,
  });
  instance.state = "ready";
  instance.connection = { handle: { binding: { instance_id: "root" } } };
  const task = new Task(instance, instance.connection, undefined, root);
  instance.tasks.add(task);
  task.binding = { instance_id: "scope" };
  task.call = async () => {};
  await task.acknowledge();

  const registry = join(root, "registry");
  function publish(changes = {}, instanceId = "root") {
    const row = {
      adapter: "sdk", binding_id: "app", instance_id: instanceId, session_epoch: "epoch",
      cwd: root, active: true, slot: 1,
    };
    const data = {
      version: "aw-sec-session-registry/v1alpha1", next_slot: 3,
      sessions: { a: { ...row, ...changes }, b: { ...row, slot: 2 } },
    };
    writeFileSync(registry + ".new", JSON.stringify(data), { mode: 0o600 });
    renameSync(registry + ".new", registry);
  }
  const map = join(root, "map");
  const carrier = TidCarrier.fromMmapFile(map, registry);
  const run = (fn, id = "a") => carrier.runToolSync(task, id, "epoch", fn);
  const tid = nativeTid();
  const index = tid % 1024;
  const check = (slot) => checkMarker(readFileSync(map), tid, slot);
  return { carrier, check, index, instance, map, publish, registry, run, task, tid, TidCarrier };
}

if (!isMainThread) {
  const { serveFileReads } = await import("../examples/file-worker.mjs");
  const { root, endpoint, fd, registry } = workerData;
  const { Instance } = await import(pathToFileURL(join(root, "client.mjs")));
  const { TidCarrier } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
  const instance = new Instance({
    endpoint, cwd: root, target: "app", availability: "required",
    capabilities: { adapter: "sdk", version: "aw-hook-source/v1", entrypoint: "application", events: {} },
    install: (routes) => routes.hooks.length === 0,
  });
  const carrier = TidCarrier.fromFd(fd, registry);
  try {
    await instance.connect();
    parentPort.postMessage(nativeTid());
    await serveFileReads(instance, carrier);
  } finally {
    carrier.close();
    await instance.close();
  }
} else {
  test("trusted synchronous tools publish only on the executing Linux thread", async (t) => {
    const temp = mkdtempSync(join(realpathSync(tmpdir()), "aw-node-tid-"));
    t.after(() => rmSync(temp, { recursive: true, force: true }));
    // Keep the source layout so shared native helpers resolve as in a checkout.
    symlinkSync(join(sdk, "../../crates"), join(temp, "crates"));
    const root = join(temp, "sdk/typescript/src");
    build(root);
    const { carrier, check, index, instance, map, publish, registry, run, task, TidCarrier } =
      await fixture(root);
    t.after(() => carrier.close());
    const reset = () => writeFileSync(map, Buffer.alloc(1024 * 16), { mode: 0o600 });
    reset();
    publish();
    const denied = (code) => assert.throws(() => run(assert.fail), { code });

    await t.test("a profile can select an existing host binding at a sync operation", async (t) => {
      const { currentExecutionContext } = await import("../src/sources.mjs");
      const { appFixture, field, hook, installProfile, policyFixture, profile, target, toolRoutes } =
        await import("./profile-fixture.mjs");
      const app = appFixture(t, {
        "main.cjs": "exports.invoke = async (input, session, op) => { await Promise.resolve(); return op(); };",
      });
      const service = await policyFixture(t, app.root, [toolRoutes[0]]);
      const source = await installProfile(t, profile([target("invoke", {
        call: "async",
        hooks: { "tool.before": hook(["block", "replace_input"], ["block"]) },
        fields: { tool_name: { const: "read" }, input: field("arg.0", "json"), session_id: field("arg.1") },
      })]), { resolveFrom: app.entry });
      const { invoke } = createRequire(app.entry)("profile-fixture");
      await source.activate({ endpoint: service.endpoint, target: "fixture" });
      try {
        const operation = () => run(() => check(2), currentExecutionContext().sessionId);
        assert.equal(await invoke({}, "b", operation), 2);
        check(0);
      } finally {
        await source.teardown();
      }
    });

    await t.test("success, nested collision, throw and thread reuse", () => {
      assert.equal(run(() => {
        denied("tid_carrier_slot_collision");
        return check(1);
      }), 1);
      check(0);
      const error = new Error("tool");
      assert.throws(() => run(() => { check(2); throw error; }, "b"), (e) => e === error);
      check(0);
    });

    async function fileWorker(t) {
      const { policyFixture } = await import("./profile-fixture.mjs");
      const { endpoint } = await policyFixture(t, temp, []);
      publish({}, "parent");
      const workerMap = map + ".worker";
      const empty = Buffer.alloc(1024 * 16);
      writeFileSync(workerMap, empty, { mode: 0o600 });
      const fd = openSync(workerMap, "r+");
      const worker = new Worker(new URL(import.meta.url), { workerData: { root, endpoint, fd, registry } });
      t.after(async () => {
        await worker.terminate();
        closeSync(fd);
        publish();
      });
      const exit = new Promise((resolve) => worker.once("exit", resolve));
      const message = async () => (await once(worker, "message", { signal: AbortSignal.timeout(10000) }))[0];
      const read = (sessionId, path, sessionEpoch = "epoch") => {
        worker.postMessage({ sessionId, path, sessionEpoch });
        return message();
      };
      const tid = await message();
      assert.notEqual(tid, process.pid);
      const cleared = () => {
        assert.deepEqual(readFileSync(workerMap), empty);
        assert.deepEqual(readFileSync(map), empty);
        fstatSync(fd);
      };
      return { tid, worker, workerMap, read, cleared, exit };
    }

    await t.test("file requests use the worker TID and clear it before reply", { timeout: 15000 }, async (t) => {
      const { tid, worker, workerMap, read, cleared, exit } = await fileWorker(t);
      for (const [session, slot] of [["a", 1], ["b", 2]]) {
        // Reading the mapping itself captures the marker during the actual read.
        const { bytes } = await read(session, workerMap);
        checkMarker(bytes, tid, slot);
        cleared();
        assert.deepEqual(await read(session, workerMap + ".missing"), { error: "ENOENT" });
        cleared();
      }
      worker.postMessage(null);
      assert.equal(await exit, 0);
      cleared();
    });

    await t.test("a stale dispatch epoch stops the file worker", { timeout: 15000 }, async (t) => {
      const { workerMap, read, cleared, exit } = await fileWorker(t);
      await assert.rejects(read("a", workerMap, "old"), { code: "tid_carrier_binding_mismatch" });
      assert.notEqual(await exit, 0);
      cleared();
    });

    await t.test("direct dispatch keeps the original epoch on the calling thread", async () => {
      const { SessionCarrier } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
      const marks = [];
      const tid = Number(readlinkSync("/proc/thread-self").split("/").at(-1));
      const direct = new SessionCarrier((marker) => {
        assert.equal(Number(readlinkSync("/proc/thread-self").split("/").at(-1)), tid);
        marks.push(marker);
        return true;
      });
      const first = { instanceId: "root", sessionId: "B/测试", sessionEpoch: "first" };
      const second = { ...first, sessionEpoch: "second" };
      const call = (fn, epoch = "first") => direct.runToolSync(task, first.sessionId, epoch, fn);
      assert.throws(() => call(async () => {}), { code: "tid_carrier_unsupported_tool" });
      assert.throws(() => call(assert.fail, " "), { code: "tid_carrier_binding_mismatch" });
      assert.throws(() => direct.runToolSync(null, "B", "first", assert.fail),
        { code: "tid_carrier_session_unacknowledged" });
      assert.deepEqual(marks, []);
      assert.throws(() => call(() => {
        assert.ok(Object.isFrozen(marks.at(-1)));
        assert.equal(call(() => "result", "second"), "result");
        throw new Error("tool failed");
      }), /tool failed/);
      assert.deepEqual(marks, [first, second, first, null]);
      assert.throws(() => new SessionCarrier(async () => true), { code: "tid_carrier_invalid_writer" });
      const broken = new SessionCarrier((marker) => marker !== null);
      assert.throws(() => broken.runToolSync(task, "B", "first", () => 1),
        { code: "tid_carrier_publication_failed" });
      assert.throws(() => broken.runToolSync(task, "B", "second", assert.fail),
        { code: "tid_carrier_publication_failed" });
      const rejected = () => Promise.reject(new Error("unexpected async result"));
      assert.throws(() => call(rejected), { code: "tid_carrier_unsupported_tool" });
      assert.equal(marks.at(-1), null);
      for (const write of [() => false, () => undefined, rejected]) {
        const denied = new SessionCarrier(write);
        assert.throws(() => denied.runToolSync(task, "B", "first", assert.fail),
          { code: "tid_carrier_publication_failed" });
      }
    });

    await t.test("async and lazy functions are rejected", () => {
      let entered = false;
      const asyncFn = async () => { entered = true; };
      for (const fn of [asyncFn, asyncFn.bind(null), function* () {}, async function* () {}])
        assert.throws(() => run(fn), { code: "tid_carrier_unsupported_tool" });
      assert.equal(entered, false);
      assert.throws(() => run(() => Promise.resolve()), { code: "tid_carrier_unsupported_tool" });
      check(0);
    });

    await t.test("requires current, acknowledged, non-cancelled Scope", () => {
      for (const [obj, field, invalid] of [
        [task, "closed", true], [task, "closing", true], [task, "fallback", true],
        [task, "acknowledged", false], [task, "acknowledgementDeferred", true],
        [task, "connectionError", new Error()], [task.connection, "released", true],
        [instance, "connection", {}], [instance, "state", "unavailable"],
        [instance, "tasks", new Set()],
      ]) {
        const original = obj[field];
        obj[field] = invalid;
        denied("tid_carrier_session_unacknowledged");
        obj[field] = original;
      }
      task.signal = AbortSignal.abort();
      assert.throws(() => run(assert.fail), { name: "AbortError" });
      task.signal = undefined;
      check(0);
    });

    await t.test("registry changes take effect before the next tool", () => {
      for (const key of ["adapter", "binding_id", "cwd", "instance_id", "session_epoch"]) {
        publish({ [key]: "wrong" });
        denied("tid_carrier_binding_mismatch");
      }
      for (const changes of [{ pending: true }, { active: false }]) {
        publish(changes);
        denied("tid_carrier_session_unbound");
      }
      for (const changes of [{ slot: 0 }, { slot: 2 }, { pending: "no" }]) {
        publish(changes);
        denied("invalid_session_registry");
      }
      chmodSync(registry, 0o644);
      denied("tid_carrier_private_file_required");
      rmSync(registry);
      denied("tid_carrier_session_unbound");
      symlinkSync(map, registry);
      denied("ELOOP");
      publish();
      run(() => check(1));
    });

    await t.test("the socket receiver rejects invalid packets and closes every FD", async (t) => {
      const { connectSightSessionWriterSync } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
      const socketPath = join(temp, "handoff");
      const peerUid = process.geteuid();
      const server = spawn("python3", ["-c", `
import json, socket, sys, tempfile, uuid
with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, tempfile.TemporaryFile() as file:
    server.bind(sys.argv[1])
    server.listen()
    server.settimeout(5)
    print("ready", flush=True)
    for count, size in [(-1, 0), (-1, 0), (0, 1), (1, 4097), (2, 1), (3, 1), (1, 1), (1, 0)]:
        with server.accept()[0] as peer:
            peer.settimeout(5)
            if count >= 0:
                status = dict(registration_id=str(uuid.uuid4()), instance_key=str(uuid.uuid4()), carrier_abi=3)
                packet = b"x" * size or json.dumps([3, 1024, 64, status]).encode()
                socket.send_fds(peer, [packet], [file.fileno()] * count)
            assert peer.recv(1024) == b""
`, socketPath], { timeout: 10000, stdio: ["ignore", "pipe", "inherit"] });
      const exit = once(server, "exit");
      t.after(() => server.kill());
      await once(server.stdout, "data", { signal: AbortSignal.timeout(5000) });
      const reject = (code, extra = {}) => {
        const before = readdirSync("/proc/self/fd");
        assert.throws(() => connectSightSessionWriterSync({ socketPath, peerUid, ...extra }), { code });
        assert.deepEqual(readdirSync("/proc/self/fd"), before);
      };
      reject("tid_carrier_invalid_call", { socketPath: "relative" });
      reject("tid_carrier_invalid_call", { timeoutMs: 0 });
      reject("tid_carrier_binding_mismatch", { peerUid: peerUid + 1 });
      reject("tid_carrier_handoff_failed", { timeoutMs: 20 });
      for (let i = 0; i < 5; i++) reject("tid_carrier_invalid_handoff");
      reject(process.arch === "x64" ? "tid_carrier_invalid_map" : "tid_carrier_bpf_architecture",
        { awInstanceId: "worker" });
      assert.deepEqual(await exit, [0, null]);
    });

    await t.test("the receipt identifies the registration and releases a failed handoff", async (t) => {
      const { connectSightSessionWriterSync } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
      const native = createRequire(import.meta.url)(join(root, "tid-carrier.node"));
      const registrationId = "00000000-0000-4000-8000-000000000010";
      const instanceKey = "00000000-0000-4000-8000-000000000020";
      const options = { peerUid: 1, awInstanceId: "worker" };
      const status = { registration_id: registrationId, instance_key: instanceKey, carrier_abi: 3 };
      const close = t.mock.fn();
      const map = t.mock.method(native, "sightV3", () => close);
      let fail = false;
      let packet = status;
      const connect = t.mock.method(native, "connectSight", (_path, _uid, _ms, receive) => {
        const ack = receive(42, Buffer.from(JSON.stringify([3, 1024, 64, packet])));
        assert.deepEqual(map.mock.calls.at(-1).arguments, [42, false]);
        assert.deepEqual(JSON.parse(ack), { registration_id: registrationId, carrier_abi: 3 });
        if (fail) throw new Error("send failed");
      });
      const original = process.env.AW_SIGHT_CARRIER_SOCKET;
      t.after(() => {
        if (original === undefined) delete process.env.AW_SIGHT_CARRIER_SOCKET;
        else process.env.AW_SIGHT_CARRIER_SOCKET = original;
      });
      delete process.env.AW_SIGHT_CARRIER_SOCKET;
      const mismatch = (extra = {}) => assert.throws(
        () => connectSightSessionWriterSync({ ...options, ...extra }), { code: "tid_carrier_binding_mismatch" });
      mismatch({ instanceKey: registrationId });
      assert.equal(connect.mock.calls.at(-1).arguments[0], "/run/agent-sec-core/carrier.sock");
      process.env.AW_SIGHT_CARRIER_SOCKET = "/from-env";
      mismatch({ registrationId: instanceKey });
      assert.equal(connect.mock.calls.at(-1).arguments[0], "/from-env");
      mismatch({ socketPath: "/explicit", instanceKey: "" });
      assert.equal(connect.mock.calls.at(-1).arguments[0], "/explicit");
      for (const key of ["registration_id", "instance_key"]) {
        for (const value of [undefined, "bad", "00000000-0000-0000-0000-000000000000"]) {
          packet = { ...status, [key]: value };
          if (key === "registration_id" && process.arch !== "x64") continue;
          mismatch();
        }
      }
      packet = status;
      assert.equal(map.mock.callCount(), 0);
      if (process.arch !== "x64") return;
      connectSightSessionWriterSync(options).close();
      connectSightSessionWriterSync({ ...options, registrationId, instanceKey }).close();
      assert.equal(close.mock.callCount(), 2);
      fail = true;
      assert.throws(() => connectSightSessionWriterSync(options), /send failed/);
      assert.equal(close.mock.callCount(), 3);
    });

    await t.test("Sight v3 publishes the dispatch digest and restores nested calls", async (t) => {
      const { createSightSessionWriter } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
      const file = join(root, "digest");
      const tid = nativeTid();
      writeFileSync(file, Buffer.alloc(1024 * 64), { mode: 0o600 });
      const fd = openSync(file, "r+");
      const registrationId = "00000000-0000-4000-8000-000000000010";
      const binding = { registrationId, awInstanceId: "root" };
      const status = {
        registration_id: registrationId,
        instance_key: "00000000-0000-4000-8000-000000000020",
        coverage_ready: false,
        carrier_abi: 3,
      };
      const handoff = [3, 1024, 64, status];
      let write, other;
      try {
        if (process.arch !== "x64") {
          assert.throws(() => createSightSessionWriter(fd, handoff, binding), { code: "tid_carrier_bpf_architecture" });
          return;
        }
        assert.throws(() => createSightSessionWriter(fd, handoff, binding), { code: "tid_carrier_invalid_map" });
        binding.testFile = true;
        for (const row of [[2, 1024, 64], [3, 1024, 16], [3, 1024, 1024], [3, 1, 64]])
          assert.throws(() => createSightSessionWriter(fd, [...row, status], binding), { code: "tid_carrier_invalid_abi" });
        const old = [3, 1024, 64, { ...status, carrier_abi: 2 }];
        assert.throws(() => createSightSessionWriter(fd, old, binding), { code: "tid_carrier_invalid_abi" });
        for (const delta of [{ registrationId: status.instance_key }, { awInstanceId: " " }])
          assert.throws(() => createSightSessionWriter(fd, handoff, { ...binding, ...delta }),
            { code: "tid_carrier_binding_mismatch" });
        for (const invalid of [
          { carrier_abi: 3, instance_id: registrationId },
          { ...status, registration_id: status.instance_key, instance_id: registrationId },
        ]) {
          assert.throws(() => createSightSessionWriter(fd, [3, 1024, 64, invalid], binding),
            { code: "tid_carrier_binding_mismatch" });
        }
        write = createSightSessionWriter(fd, handoff, binding);
        t.after(write.close);
        other = createSightSessionWriter(fd, handoff, binding);
        t.after(other.close);
      } finally {
        closeSync(fd);
      }
      const a = { instanceId: "root", sessionKey: "a" };
      const first = "5dacff4e83e89fd25a28950a1d0264079d74fb55b466e48631571c805a7e0525";
      const second = "7e3ec8be1127acb1d2d4144efcd6a952071fef7dd949ff738264a8cd453314ef";
      const check = (version, digest) => {
        const row = readFileSync(file).subarray(index * 64, (index + 1) * 64);
        const expected = Buffer.alloc(64);
        expected.writeBigUInt64LE(BigInt(version));
        if (digest) {
          expected.writeBigUInt64LE((BigInt(process.pid) << 32n) | BigInt(tid), 8);
          expected.write(digest, 16, "hex");
          expected.writeUInt32LE(1, 48);
          expected.writeUInt32LE(1, 52);
        }
        assert.deepEqual(row, expected);
      };
      const error = new Error("tool failed");
      for (const sessionKey of ["", " ", "a\0b", "a\nb", "é".repeat(129), "\ud800"])
        assert.throws(() => write({ ...a, sessionKey }), { code: "tid_carrier_binding_mismatch" });
      assert.throws(() => write({ ...a, instanceId: "elsewhere" }), { code: "tid_carrier_binding_mismatch" });
      assert.throws(() => write({ instanceId: "root", sessionId: "a", sessionEpoch: "epoch-1" }),
        { code: "tid_carrier_binding_mismatch" });
      assert.throws(() => write.runToolSync(null, "a", assert.fail), { code: "tid_carrier_session_unacknowledged" });
      assert.throws(() => write.runToolSync(task, "a", async () => {}), { code: "tid_carrier_unsupported_tool" });
      assert.throws(() => write.runToolSync(task, "a", assert.fail, "extra"), { code: "tid_carrier_unsupported_tool" });
      check(0);
      assert.throws(() => write.runToolSync(task, "a", () => {
        check(2, first);
        assert.throws(() => other(a), { code: "tid_carrier_slot_collision" });
        assert.throws(write.close, { code: "tid_carrier_busy" });
        assert.throws(() => write(null), { code: "tid_carrier_slot_collision" });
        check(2, first);
        write.runToolSync(task, "文é", () => check(4, second));
        check(6, first);
        throw error;
      }), (e) => e === error);
      check(8);
      other({ ...a, sessionKey: "a " });
      assert.throws(() => other.runToolSync(task, "b", assert.fail), { code: "tid_carrier_slot_collision" });
      check(10, "ac2c6fe8402c647a6d160a355aeaccc895a4883220f49284a61e615cda0616dc");
      other(null);
      check(12);
      write.runToolSync(task, "\ufeff", () =>
        check(14, "b71762868d0e5db66f5c3d1b5f4d4cae38820b931b3c83a7828fba17f4589b82"));
      write.runToolSync(task, "é".repeat(128), () =>
        check(18, "8dbd2cf3fd7f08dce67e428df897d2229cf0f05755acc6106ebd88902d2641bb"));
      check(20);
      const table = readFileSync(file);
      for (const seq of [13n, 2n ** 64n - 2n]) {
        table.writeBigUInt64LE(seq, index * 64);
        writeFileSync(file, table, { flag: "r+" });
        assert.throws(() => write(a), { code: "tid_carrier_invalid_sequence" });
        check(seq);
      }
      write.close();
      assert.throws(() => write(a), { code: "tid_carrier_closed" });
    });

    await t.test("direct identities survive nesting and reject lossy writes", async (t) => {
      const { createSessionWriter } = await import(pathToFileURL(join(root, "tid-carrier.mjs")));
      const file = join(root, "direct");
      writeFileSync(file, Buffer.alloc(1024 * 1024), { mode: 0o600 });
      const fd = openSync(file, "r+");
      const write = createSessionWriter(fd);
      const other = createSessionWriter(fd);
      closeSync(fd);
      t.after(() => other.close());
      t.after(() => write.close());
      const a = { instanceId: "i".repeat(256), sessionId: "é".repeat(256), sessionEpoch: "first" };
      const b = { instanceId: "worker", sessionId: "b", sessionEpoch: "second" };
      const tid = Number(readlinkSync("/proc/thread-self").split("/").at(-1));
      let sequence = 0n;
      for (const value of [a, b, a, null, b, null]) {
        assert.equal(write(value), true);
        if (value) {
          assert.throws(() => other(b), { code: "tid_carrier_slot_collision" });
          assert.throws(write.close, { code: "tid_carrier_busy" });
          for (const sessionId of ["", "x\0y", "é".repeat(257), "\u0085", "\ufeff", "\ud800"])
            assert.throws(() => write({ ...a, sessionId }), { code: "tid_carrier_binding_mismatch" });
        }
        const row = readFileSync(file).subarray(index * 1024, (index + 1) * 1024);
        const [owner, version] = new BigUint64Array(row.buffer, row.byteOffset, 2);
        assert.equal(owner, value ? (BigInt(process.pid) << 32n) | BigInt(tid) : 0n);
        sequence += 2n;
        assert.equal(version, sequence);
        const expected = Buffer.alloc(1008);
        if (value) {
          expected.write(value.instanceId);
          expected.write(value.sessionId, 256);
          expected.write(value.sessionEpoch, 768);
        }
        assert.deepEqual(row.subarray(16), expected);
      }
      write.close();
      assert.throws(() => write(b), { code: "tid_carrier_closed" });
    });

    await t.test("descriptor admission rejects invalid inputs and frees failed duplicates", () => {
      for (const fd of [null, -1, 1.5, NaN, 2 ** 32, "3", {}, true])
        assert.throws(() => TidCarrier.fromFd(fd, registry), { code: "tid_carrier_invalid_fd" });
      const count = () => readdirSync("/proc/self/fd").length;
      for (const [path, flags] of [[map, "r"], [registry, "r+"], ["/dev/null", "r+"]]) {
        const fd = openSync(path, flags);
        try {
          const before = count();
          assert.throws(() => TidCarrier.fromFd(fd, registry), { code: "tid_carrier_invalid_map" });
          assert.equal(count(), before);
          fstatSync(fd);
        } finally {
          closeSync(fd);
        }
        assert.throws(() => TidCarrier.fromFd(fd, registry), { code: "tid_carrier_map_unavailable" });
      }
    });

    await t.test("one mapping survives caller close, FD reuse and a thrown tool", () => {
      const mappings = () => readFileSync("/proc/self/maps", "utf8").split("\n")
        .filter((line) => line.endsWith(" " + map)).length;
      const before = mappings();
      const fd = openSync(map, "r+");
      let delegated;
      try {
        delegated = TidCarrier.fromFd(fd, registry);
        fstatSync(fd);
      } finally {
        closeSync(fd);
      }
      const other = map + ".other";
      writeFileSync(other, Buffer.alloc(1024 * 16), { mode: 0o600 });
      const replacement = openSync(other, "r+");
      const invoke = (fn, id = "a") => delegated.runToolSync(task, id, "epoch", fn);
      try {
        assert.equal(replacement, fd);
        assert.equal(mappings(), before + 1);
        assert.throws(() => invoke(() => {
          assert.throws(() => delegated.close(), { code: "tid_carrier_busy" });
          check(1);
          throw new Error("tool failed");
        }), /tool failed/);
        check(0);
        publish({ active: false });
        assert.throws(() => invoke(assert.fail), { code: "tid_carrier_session_unbound" });
        publish();
        invoke(() => check(2), "b");
        check(0);
        assert.deepEqual(readFileSync(other), Buffer.alloc(1024 * 16));
      } finally {
        delegated.close();
        closeSync(replacement);
      }
      delegated.close();
      assert.equal(mappings(), before);
      assert.throws(() => invoke(assert.fail), { code: "tid_carrier_closed" });
    });

    await t.test("path replacement leaves active and new mappings independent", () => {
      const original = map + ".old";
      renameSync(map, original);
      reset();
      const next = TidCarrier.fromMmapFile(map, registry);
      try {
        run(() => {
          assert.notEqual(readFileSync(original).readBigUInt64LE(index * 16), 0n);
          check(0);
          next.runToolSync(task, "b", "epoch", () => check(2));
          check(0);
        });
        assert.deepEqual(readFileSync(original), Buffer.alloc(1024 * 16));
      } finally {
        next.close();
        renameSync(original, map);
      }
    });

    await t.test("occupied, malformed or missing maps prevent tool entry", () => {
      const occupied = readFileSync(map);
      occupied[index * 16] = 1;
      writeFileSync(map, occupied);
      denied("tid_carrier_slot_collision");
      assert.deepEqual(readFileSync(map), occupied);
      writeFileSync(map, "short");
      denied("tid_carrier_invalid_map");
      reset();
      const pin = TidCarrier.fromBpfPin(map, registry);
      assert.throws(() => pin.runToolSync(task, "a", "epoch", assert.fail),
        { code: "tid_carrier_map_unavailable" });
      pin.close();
      assert.throws(() => pin.runToolSync(task, "a", "epoch", assert.fail),
        { code: "tid_carrier_closed" });
      check(0);
    });
  });
}
