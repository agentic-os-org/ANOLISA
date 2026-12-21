import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import { chmod, mkdtemp, rename, rm } from "node:fs/promises";
import { once } from "node:events";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { AwError, Instance, Task } from "../src/client.mjs";
import { rpc } from "../src/transport.mjs";
import { bindings, contract, makeClient, payload, setup } from "./cleanup-fixture.mjs";

async function until(predicate, timeoutMs = 4000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  throw new Error("condition deadline exceeded");
}


// Stage failures: controller stop, child Task release and root release.
function fixture({ stop, children = [], root }) {
  const instance = new Instance({
    endpoint: "/unused", target: "app", availability: "required",
    capabilities: { events: {} }, install: () => true,
  });
  const connection = { identity: {}, handle: {} };
  instance.connection = connection;
  instance.controller = { stop: async () => { if (stop) throw stop; } };
  for (const [error, shared = true] of children) {
    const task = {
      connection: shared ? connection : { identity: {}, handle: {} },
      close: async () => { if (error && !task.connection.released) throw error; },
    };
    instance.tasks.add(task);
  }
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
    socket.on("data", async (chunk) => {
      data = Buffer.concat([data, chunk]);
      if (data.length < 4 || data.length < data.readUInt32BE(0) + 4) return;
      const reply = await handler(JSON.parse(data.subarray(4)), socket);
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

test("manual retries after stop leave background releases paused", async () => {
  const identity = { generation: "g1", config_revision: "c1" };
  let attempts = 0;
  await withSocket(
    ({ operation }) => {
      if (operation.method === "release_instance" && ++attempts < 3)
        return { identity, result: null, error: "instance_release_timeout" };
      return { identity, result: {}, error: null };
    },
    async (endpoint) => {
      const instance = makeClient(endpoint);
      const connection = { identity };
      instance.connection = connection;
      const task = new Task(instance, connection);
      task.binding = { instance_id: "child" };
      await assert.rejects(task.close(), { code: "instance_release_timeout" });
      await instance.stop();
      assert.equal(attempts, 1);
      await instance.retryRelease();
      assert.equal(attempts, 2);
      assert(instance.releases.has(task));
      assert.equal(instance.releasePaused, true);
      assert.equal(instance.releaseTimer, undefined);
      await instance.retryRelease();
      assert.equal(attempts, 3);
      assert.equal(instance.releases.size, 0);
      assert.equal(instance.releasePaused, true);
      assert.equal(instance.releaseTimer, undefined);
    },
  );
});

test("child release ETIMEDOUT and instance_release_timeout preserve siblings while stale_service retires", async () => {
  const identity = { generation: "g1", config_revision: "c1" };
  let mode = "timeout";
  await withSocket((request) => {
    if (request.operation.method === "release_instance") {
      if (mode === "timeout" && request.operation.instance_id === "child-1") return null;
      if (mode === "service_timeout" && request.operation.instance_id === "child-1") {
        mode = "service_drained";
        return { identity, result: null, error: "instance_release_timeout" };
      }
      if (mode === "service_drained" && request.operation.instance_id === "child-1")
        return { identity, result: null, error: "unknown_instance" };
      if (mode === "stale") return { identity, result: null, error: "stale_service" };
      return { identity, result: { released: true }, error: null };
    }
    return { identity, result: { code: 0, stdout: [], stderr: [] }, error: null };
  }, async (endpoint) => {
    const setupPair = () => {
      const instance = new Instance({
        endpoint, target: "app", availability: "required", timeoutMs: 80, reconnectMs: 100,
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
    await timedOut.instance.stop();

    mode = "service_timeout";
    const serviceTimedOut = setupPair();
    await assert.rejects(serviceTimedOut.first.close(), { code: "instance_release_timeout", unavailable: false });
    assert.equal(serviceTimedOut.first.closed, false);
    assert.equal(serviceTimedOut.instance.releases.has(serviceTimedOut.first), true);
    assert.equal(serviceTimedOut.instance.connection.releaseError, undefined);
    assert.equal(serviceTimedOut.instance.state, "ready");
    assert.equal((await serviceTimedOut.sibling.invoke({ event: "tool.before", step: "s" }, {})).code, 0);
    await serviceTimedOut.instance.retryRelease();
    assert.equal(serviceTimedOut.first.closed, true);
    assert.equal(serviceTimedOut.instance.releases.size, 0);
    await serviceTimedOut.sibling.close();
    assert.equal(serviceTimedOut.instance.state, "ready");
    await serviceTimedOut.instance.stop();

    mode = "stale";
    const stale = setupPair();
    await assert.rejects(stale.first.close(), { code: "stale_service", unavailable: false });
    assert.equal(stale.instance.state, "unavailable");
    assert.equal(stale.sibling.connectionError?.code, "stale_service");
    await stale.sibling.close();
    await stale.instance.stop();
  });
});

test("a failed controller withdrawal still drains child Tasks and the root registration", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint, { reconnectMs: 100 });
  try {
    await server.start();
    client.listen({ automatic: true });
    await until(() => client.state === "ready" && client.controlKey);
    const task = await client.task();
    assert.equal(await bindings(server.endpoint), 2);
    const failure = new AwError("sdk_control_withdraw_failed");
    const call = client.controller.call.bind(client.controller);
    client.controller.call = (command) =>
      command.action === "withdraw" ? Promise.reject(failure) : call(command);
    await assert.rejects(client.close(), (error) => error === failure);
    assert.equal(client.controller.finished, true);
    assert.equal(task.closed, true);
    assert.equal(client.state, "closed");
    assert.equal(client.connection, undefined);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("an offline root release keeps its handle; concurrent retries share one release", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  try {
    await server.start();
    await client.connect();
    const connection = client.connection;
    await rename(server.endpoint, server.endpoint + ".offline");
    try {
      await client.close();
    } finally {
      await rename(server.endpoint + ".offline", server.endpoint);
    }
    assert.equal(client.state, "closed");
    assert.equal(client.connection, connection);
    assert.equal(connection.released, undefined);
    assert.equal(await bindings(server.endpoint), 1);
    const release = client.releaseRegistration.bind(client);
    let releases = 0;
    client.releaseRegistration = (value) => (releases++, release(value));
    await Promise.all([client.close(), client.close()]);
    assert.equal(releases, 1);
    assert.equal(connection.released, true);
    assert.equal(client.connection, undefined);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("a Task acknowledged while the Instance closes is never returned", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  const acknowledge = Task.prototype.acknowledge;
  try {
    await server.start();
    await client.connect();
    const acknowledged = Promise.withResolvers();
    const resume = Promise.withResolvers();
    Task.prototype.acknowledge = async function () {
      await acknowledge.call(this);
      acknowledged.resolve(this);
      await resume.promise;
    };
    const opening = client.task();
    const task = await acknowledged.promise;
    assert.equal(task.acknowledged, true);
    const closing = client.close();
    resume.resolve();
    await assert.rejects(opening, { code: "instance_closed" });
    await closing;
    assert.equal(task.closed, true);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    Task.prototype.acknowledge = acknowledge;
    await client.closeAttached();
    await server.close();
  }
});

test("an uncertain child release leaves healthy sibling Tasks running", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    const sibling = await client.task();
    await rename(server.endpoint, server.endpoint + ".offline");
    try {
      await assert.rejects(first.close(), (error) => error.unavailable);
    } finally {
      await rename(server.endpoint + ".offline", server.endpoint);
    }
    assert.equal(first.closed, false);
    assert.equal(client.releases.has(first), true);
    assert.equal(client.state, "ready");
    assert.equal(sibling.connectionError, undefined);
    assert.equal((await sibling.invoke(sibling.routes.hooks[0], payload())).code, 0);
    // Draining before background retry finishes retires the registration cleanly.
    await sibling.close();
    assert.equal(client.state, "unavailable");
    await client.close();
    assert.equal(first.closed, true);
    assert.equal(client.releases.size, 0);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("uncertain child releases converge in the background during sustained concurrent work", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint, { reconnectMs: 100 });
  try {
    await server.start();
    client.start();
    await until(() => client.state === "ready");
    const active = await client.task();
    assert.equal(await bindings(server.endpoint), 2);
    const failed = [];
    for (let i = 0; i < 5; i++) {
      const child = await client.task();
      failed.push(child);
      if (i === 4) {
        // Fifth child: Service processed release_instance, but the reply was lost.
        await rpc(server.endpoint, child.connection.identity, {
          method: "release_instance", instance_id: child.binding.instance_id,
        }, 500);
        child.uncertainRelease = {
          identity: structuredClone(child.connection.identity),
          scopeId: child.binding.instance_id,
        };
      }
      await rename(server.endpoint, server.endpoint + ".offline");
      try {
        await assert.rejects(child.close(), (error) => error.unavailable);
      } finally {
        await rename(server.endpoint + ".offline", server.endpoint);
      }
    }
    assert.equal(client.state, "ready");
    assert.equal((await active.invoke(active.routes.hooks[0], payload())).code, 0);
    // All 5 unconfirmed child Scopes converge without active ever closing.
    await until(() => client.releases.size === 0);
    assert.equal(failed.every((task) => task.closed), true);
    assert.equal(client.state, "ready");
    assert.equal(await bindings(server.endpoint), 2);
    assert.equal((await active.invoke(active.routes.hooks[0], payload())).code, 0);
    await active.close();
    assert.equal(client.state, "ready");
    assert.equal(await bindings(server.endpoint), 1);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("event cleanup transport failure fences only the owning Task on a real Service", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    const sibling = await client.task();
    await rename(server.endpoint, server.endpoint + ".offline");
    try {
      await first.abortEvent(first.routes.hooks[0], payload());
    } finally {
      await rename(server.endpoint + ".offline", server.endpoint);
    }
    assert.equal(first._activeScope(), false);
    await assert.rejects(first.call({ method: "status" }), (error) => error.unavailable);
    assert.equal(client.state, "ready");
    assert.equal(sibling._activeScope(), true);
    assert.equal(sibling.connectionError, undefined);
    assert.equal((await sibling.invoke(sibling.routes.hooks[0], payload())).code, 0);
    await Promise.all([first.close(), sibling.close()]);
    assert.equal(await bindings(server.endpoint), 1);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("transient endpoint_identity retains pending release and verifies identity before retry", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint, { reconnectMs: 100 });
  try {
    await server.start();
    await client.connect();
    const active = await client.task();
    const child = await client.task();
    assert.equal(await bindings(server.endpoint), 3);
    await chmod(server.endpoint, 0o666);
    try {
      await assert.rejects(child.close(), { code: "endpoint_identity", unavailable: false });
    } finally {
      await chmod(server.endpoint, 0o600);
    }
    assert.equal(child.closed, false);
    assert.equal(client.releases.has(child), true);
    assert.equal(client.state, "ready");
    assert.equal(await bindings(server.endpoint), 3);
    await until(() => client.releases.size === 0);
    assert.equal(child.closed, true);
    assert.equal(client.state, "ready");
    assert.equal(await bindings(server.endpoint), 2);
    await active.close();
    assert.equal(await bindings(server.endpoint), 1);
  } finally {
    await client.closeAttached();
    await server.close();
  }

  const g1 = { generation: "g1", config_revision: "c1" };
  const g2 = { generation: "g2", config_revision: "c1" };
  const releaseCalls = [];
  await withSocket((request) => {
    if (request.operation.method === "release_instance") releaseCalls.push(request);
    return { identity: g2, result: { sdk_protocol: contract.sdk_protocol }, error: null };
  }, async (endpoint) => {
    const instance = new Instance({
      endpoint, target: "app", availability: "required", timeoutMs: 80, reconnectMs: 100,
      capabilities: { events: {} }, install: () => true,
    });
    const connection = { identity: g1, handle: { binding: { instance_id: "root" } }, routes: { events: {}, hooks: [] } };
    instance.connection = connection;
    instance.state = "ready";
    const task = new Task(instance, connection);
    task.binding = { instance_id: "child-g1" };
    task.acknowledged = true;
    instance.tasks.add(task);
    await chmod(endpoint, 0o666);
    try {
      await assert.rejects(task.close(), { code: "endpoint_identity" });
    } finally {
      await chmod(endpoint, 0o600);
    }
    assert.equal(task.closed, false);
    await instance.retryRelease();
    assert.equal(releaseCalls.length, 0);
    assert.equal(task.closed, true);
    assert.equal(instance.releases.size, 0);
    assert.equal(instance.state, "unavailable");
    await instance.stop();
  });
});

test("a confirmed root release wins over a late child release reply during reconnect", { timeout: 10000 }, async () => {
  const identity = { generation: "g1", config_revision: "c1" };
  const received = Promise.withResolvers();
  const drained = Promise.withResolvers();
  await withSocket(async ({ operation }) => {
    let result;
    if (operation.method === "release_instance") {
      received.resolve();
      await drained.promise;
      return { identity, result: null, error: "unknown_instance" };
    }
    if (operation.method === "status") result = { sdk_protocol: contract.sdk_protocol };
    else if (operation.command.action === "release")
      result = { state: "released", handle: operation.command.handle };
    else result = { state: "ready", handle: { id: "new" }, routes: { hooks: [], events: {} } };
    return { identity, result, error: null };
  }, async (endpoint) => {
    const client = makeClient(endpoint);
    const connection = { identity, handle: { id: "retired" } };
    client.retired = connection;
    const child = new Task(client, connection);
    child.binding = { instance_id: "child" };
    client.releases.add(child);
    const release = client.releaseRegistration.bind(client);
    client.releaseRegistration = async (root) => {
      await release(root);
      drained.resolve();
    };
    try {
      const retry = client.retryRelease();
      await received.promise;
      assert.equal(await client.connect(), true);
      await retry;
      assert.equal(child.closed, true);
      assert.equal(client.releases.size, 0);
    } finally {
      drained.resolve();
      await client.close();
    }
  });
});

test("slow pending child releases do not delay Controller polling", { timeout: 10000 }, async () => {
  const identity = { generation: "g1", config_revision: "c1" };
  const pollTimes = [];
  let releaseAttempts = 0;
  await withSocket((request) => {
    if (request.operation.method === "status")
      return {
        identity,
        result: { sdk_protocol: contract.sdk_protocol, sdk_control_protocol: "aw-sdk-control/v1" },
        error: null,
      };
    if (request.operation.method === "sdk_control") {
      if (request.operation.command.action === "poll") pollTimes.push(performance.now());
      return { identity, result: { application_id: "app", request: null }, error: null };
    }
    if (request.operation.method === "release_instance") {
      releaseAttempts++;
      return null; // Stall until 150ms client timeout.
    }
    return { identity, result: {}, error: null };
  }, async (endpoint) => {
    const instance = new Instance({
      endpoint, target: "app", availability: "required", timeoutMs: 150, reconnectMs: 100,
      capabilities: { events: {} }, install: () => true,
    });
    const connection = { identity, handle: { binding: { instance_id: "root" } }, routes: { events: {}, hooks: [] } };
    instance.connection = connection;
    instance.state = "ready";
    for (let i = 0; i < 6; i++) {
      const task = new Task(instance, connection);
      task.binding = { instance_id: `slow-${i}` };
      task.acknowledged = true;
      task.pendingReleaseError = new AwError("ETIMEDOUT", { transport: true });
      instance.releases.add(task);
    }
    instance.listen({ automatic: false });
    try {
      await until(() => pollTimes.length >= 4 && releaseAttempts >= 1);
      for (let i = 1; i < 4; i++)
        assert(
          pollTimes[i] - pollTimes[i - 1] < 350,
          `poll interval ${pollTimes[i] - pollTimes[i - 1]}ms was stalled by release backlog`,
        );
    } finally {
      await instance.stop();
    }
    assert.equal(instance.releaseTimer, undefined);
  });
});

test("stop pauses pending release retries and start or listen re-arms them", { timeout: 10000 }, async () => {
  const identity = { generation: "g1", config_revision: "c1" };
  let failRemaining = 0;
  let releaseAttempts = 0;
  await withSocket((request) => {
    if (request.operation.method === "status")
      return {
        identity,
        result: { sdk_protocol: contract.sdk_protocol, sdk_control_protocol: "aw-sdk-control/v1" },
        error: null,
      };
    if (request.operation.method === "sdk_control")
      return { identity, result: { application_id: "app", request: null }, error: null };
    if (request.operation.method === "release_instance") {
      releaseAttempts++;
      if (failRemaining > 0) {
        failRemaining--;
        return { identity, result: null, error: "instance_release_timeout" };
      }
      return { identity, result: {}, error: null };
    }
    return { identity, result: {}, error: null };
  }, async (endpoint) => {
    for (const resume of ["start", "listen"]) {
      failRemaining = 2;
      releaseAttempts = 0;
      const instance = new Instance({
        endpoint, target: "app", availability: "required", timeoutMs: 120, reconnectMs: 100,
        capabilities: { events: {} }, install: () => true,
      });
      const connection = { identity, handle: { binding: { instance_id: "root" } }, routes: { events: {}, hooks: [] } };
      instance.connection = connection;
      instance.state = "ready";
      const sibling = new Task(instance, connection);
      sibling.binding = { instance_id: `sibling-${resume}` };
      sibling.acknowledged = true;
      instance.tasks.add(sibling);
      const task = new Task(instance, connection);
      task.binding = { instance_id: `child-${resume}` };
      task.acknowledged = true;
      instance.tasks.add(task);

      await assert.rejects(task.close(), { code: "instance_release_timeout" });
      assert.equal(releaseAttempts, 1);
      assert.equal(instance.releases.size, 1);

      await instance.stop();
      assert.equal(instance.releaseTimer, undefined);
      await new Promise((resolve) => setTimeout(resolve, 250));
      assert.equal(releaseAttempts, 1);
      assert.equal(instance.releases.size, 1);

      if (resume === "start") instance.start();
      else instance.listen({ automatic: false });
      try {
        await until(() => instance.releases.size === 0 && task.closed, 450);
        assert.equal(releaseAttempts, 3);
      } finally {
        await instance.stop();
      }
    }
  });
});

test("input the Service rejects fails only its own callback and leaves the Task usable", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    const sibling = await client.task();
    const hook = first.routes.hooks[0];
    assert.equal((await first.invoke(hook, payload())).code, 0);
    for (const probe of [1e20, -(2 ** 63), JSON.rawJSON("1e400"), JSON.rawJSON("18446744073709551616"), "caf\udce9.txt"]) {
      await assert.rejects(
        first.invoke(hook, { ...payload(), probe }),
        (error) => error.code === "sdk_input_invalid" && !error.unavailable,
      );
    }
    assert.equal(client.state, "ready");
    assert.equal(first.connectionError, undefined);
    assert.equal(sibling.connectionError, undefined);
    assert.equal(first._activeScope(), true);
    for (let i = 0; i < 2; i++) assert.equal((await first.invoke(hook, payload())).code, 0);
    assert.equal((await sibling.invoke(hook, payload())).code, 0);
    await Promise.all([first.close(), sibling.close()]);
    assert.equal(await bindings(server.endpoint), 1);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("a real connection drop on a callback still retires the registration", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  // A peer that accepts and closes without replying, standing in at the Service endpoint.
  const stub = net.createServer((socket) => socket.destroy());
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    await rename(server.endpoint, server.endpoint + ".real");
    try {
      await new Promise((resolve) => stub.listen(server.endpoint, resolve));
      await chmod(server.endpoint, 0o600);
      await assert.rejects(first.invoke(first.routes.hooks[0], payload()), (error) => error.unavailable);
    } finally {
      await new Promise((resolve) => stub.close(resolve));
      await rename(server.endpoint + ".real", server.endpoint);
    }
    assert.equal(client.state, "unavailable");
    assert.equal(first.connectionError?.unavailable, true);
    await assert.rejects(first.call({ method: "status" }), (error) => error.unavailable);
  } finally {
    await client.closeAttached().catch(() => {});
    await server.close();
  }
});
