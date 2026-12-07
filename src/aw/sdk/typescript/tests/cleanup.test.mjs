import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import { once } from "node:events";
import { chmod, mkdtemp, rm } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { AwError, Instance, Task } from "../src/client.mjs";

// Stage failures: controller stop, child Task release and root release.
function fixture({ stop, children = [], root }) {
  const instance = new Instance({
    endpoint: "/unused", target: "app", availability: "required",
    capabilities: { events: {} }, install: () => true,
  });
  const connection = { identity: {}, handle: {} };
  instance.connection = connection;
  instance.controller = { stop: async () => { if (stop) throw stop; } };
  for (const [error, shared = true] of children)
    instance.tasks.add({
      connection: shared ? connection : { identity: {}, handle: {} },
      close: async () => { if (error) throw error; },
    });
  instance.releaseRegistration = async (value) => {
    if (root) throw root;
    value.released = true;
  };
  return instance;
}

test("cleanup reports cancellation first, then the earliest unresolved stage", async (t) => {
  const reports = t.mock.method(process.stderr, "write", () => true);
  const stop = new AwError("stop_failed");
  const child = new AwError("child_failed", { message: "private payload" });
  const root = new AwError("root_failed");
  const cancelled = new DOMException("native cancellation", "AbortError");
  await assert.rejects(fixture({ stop, children: [[child]], root }).close(), (e) => e === stop);
  await assert.rejects(fixture({ children: [[child]], root }).close(), (e) => e === child);
  await assert.rejects(fixture({ stop, children: [[cancelled]], root }).close(), (e) => e === cancelled);
  // A confirmed root release drains children on its own registration only.
  const drained = fixture({ children: [[child]] });
  await drained.close();
  assert.equal(drained.connection, undefined);
  await assert.rejects(fixture({ children: [[child, false]] }).close(), (e) => e === child);
  const messages = reports.mock.calls.map((call) => String(call.arguments[0]));
  assert(messages.includes("AW cleanup error suppressed; cause=root_failed\n"));
  assert(messages.includes("AW cleanup error suppressed; cause=child_failed\n"));
  assert(!messages.some((message) => message.includes("private payload")));
});

test("a failed root release keeps the registration handle for retry", async () => {
  const root = new AwError("release_not_confirmed");
  const instance = fixture({ root });
  const connection = instance.connection;
  await assert.rejects(Promise.all([instance.close(), instance.close()]), (e) => e === root);
  assert.equal(instance.connection, connection);
  assert.equal(instance.state, "closed");
  instance.releaseRegistration = async (value) => { value.released = true; };
  await instance.close();
  assert.equal(connection.released, true);
  assert.equal(instance.connection, undefined);
});

async function withSocket(handler, fn) {
  const dir = await mkdtemp(join(tmpdir(), "aw-cleanup-"));
  const endpoint = join(dir, "aw.sock");
  const sockets = new Set();
  const server = net.createServer((socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    socket.on("error", () => {});
    let data = Buffer.alloc(0);
    socket.on("data", (chunk) => {
      data = Buffer.concat([data, chunk]);
      if (data.length < 4 || data.length < data.readUInt32BE(0) + 4) return;
      const reply = handler(JSON.parse(data.subarray(4)), socket);
      if (!reply) return;
      const body = Buffer.from(JSON.stringify({ api_version: "aw-service/v1alpha7", ...reply }));
      const size = Buffer.alloc(4);
      size.writeUInt32BE(body.length);
      socket.end(Buffer.concat([size, body]));
    });
  });
  server.listen(endpoint);
  await once(server, "listening");
  await chmod(endpoint, 0o600);
  try {
    return await fn(endpoint);
  } finally {
    for (const socket of sockets) socket.destroy();
    await new Promise((resolve) => server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  }
}

test("child release ETIMEDOUT preserves healthy siblings while stale_service retires immediately", async () => {
  const identity = { generation: "g1", config_revision: "c1" };
  let mode = "timeout";
  await withSocket((request) => {
    if (request.operation.method === "release_instance") {
      if (mode === "timeout" && request.operation.instance_id === "child-1") return null;
      if (mode === "stale") return { identity, result: null, error: "stale_service" };
      return { identity, result: { released: true }, error: null };
    }
    return { identity, result: { code: 0, stdout: [], stderr: [] }, error: null };
  }, async (endpoint) => {
    const setupPair = () => {
      const instance = new Instance({
        endpoint, target: "app", availability: "required", timeoutMs: 80,
        capabilities: { events: {} }, install: () => true,
      });
      const connection = { identity, handle: { binding: { instance_id: "root" } }, routes: { events: {}, hooks: [] } };
      instance.connection = connection;
      instance.state = "ready";
      const makeTask = (id) => {
        const task = new Task(instance, connection);
        task.binding = { instance_id: id };
        task.acknowledged = true;
        instance.tasks.add(task);
        return task;
      };
      return { instance, first: makeTask("child-1"), sibling: makeTask("child-2") };
    };

    const timedOut = setupPair();
    await assert.rejects(timedOut.first.close(), { code: "ETIMEDOUT", unavailable: true });
    assert.equal(timedOut.instance.state, "ready");
    assert.equal(timedOut.sibling.connectionError, undefined);
    assert.equal((await timedOut.sibling.invoke({ event: "tool.before", step: "s" }, {})).code, 0);
    await timedOut.sibling.close();
    assert.equal(timedOut.instance.state, "unavailable");

    mode = "stale";
    const stale = setupPair();
    await assert.rejects(stale.first.close(), { code: "stale_service", unavailable: false });
    assert.equal(stale.instance.state, "unavailable");
    assert.equal(stale.sibling.connectionError?.code, "stale_service");
    await stale.sibling.close();
  });
});
