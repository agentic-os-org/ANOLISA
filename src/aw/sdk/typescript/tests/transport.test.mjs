import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import { mkdtemp, chmod, rm, readFile } from "node:fs/promises";
import { once } from "node:events";
import { Instance, presentApprovals } from "../src/client.mjs";
import { integersFit, rpc, surrogatesPaired } from "../src/transport.mjs";

const contract = JSON.parse(
  await readFile(
    new URL("../../tests/fixtures/contract.json", import.meta.url),
  ),
);
const identity = {
  generation: "test-generation",
  config_revision: "test-revision",
};
async function server(handler, options = {}) {
  const directory = await mkdtemp("/tmp/aw-sdk-wire-");
  const endpoint = `${directory}/aw.sock`;
  const sockets = new Set();
  const listener = net.createServer(options, (socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    socket.on("error", () => {});
    let data = Buffer.alloc(0);
    socket.on("data", (chunk) => {
      data = Buffer.concat([data, chunk]);
      if (data.length < 4 || data.length < data.readUInt32BE(0) + 4) return;
      const request = JSON.parse(data.subarray(4));
      const reply = (result, error = null, end = true) => {
        const body = Buffer.from(
          JSON.stringify({
            api_version: contract.service_protocol,
            identity,
            result,
            error,
          }),
        );
        const size = Buffer.alloc(4);
        size.writeUInt32BE(body.length);
        if (socket.destroyed) return;
        const frame = Buffer.concat([size, body]);
        if (end) socket.end(frame);
        else socket.write(frame);
      };
      handler(request.operation, reply, socket, request);
    });
  });
  listener.listen(endpoint);
  await once(listener, "listening");
  await chmod(endpoint, 0o600);
  return {
    endpoint,
    async close() {
      for (const socket of sockets) socket.destroy();
      listener.close();
      await once(listener, "close");
      await rm(directory, { recursive: true });
    },
  };
}

test("sequential requests wait for the service to release the connection", async () => {
  let retired = 0;
  const peer = await server((_op, reply, socket) => {
    reply({ available: true }, null, false);
    socket.on("end", () => {
      retired++;
      socket.end();
    });
  }, { allowHalfOpen: true });
  try {
    for (const expected of [1, 2]) {
      await rpc(peer.endpoint, identity, { method: "status" }, 2000);
      assert.equal(retired, expected);
    }
  } finally {
    await peer.close();
  }
});

test("a complete reply survives a peer that holds the socket past the deadline", async () => {
  const peer = await server((_op, reply) => {
    reply({ available: true }, null, false);
  }, { allowHalfOpen: true });
  try {
    const response = await rpc(peer.endpoint, identity, { method: "status" }, 250);
    assert.deepEqual(response.result, { available: true });
  } finally {
    await peer.close();
  }
});

test("missing identity is encoded as null in a valid request frame", async () => {
  const identities = [];
  const peer = await server((_operation, reply, _socket, request) => {
    identities.push(request.identity);
    reply({ available: true });
  });
  try {
    for (const supplied of [undefined, null, identity]) {
      const response = await rpc(
        peer.endpoint,
        supplied,
        { method: "status" },
        500,
      );
      assert.deepEqual(response.result, { available: true });
    }
    assert.deepEqual(identities, [null, null, identity]);
  } finally {
    await peer.close();
  }
});

test("remote policy and Provider failures cannot impersonate transport loss", async () => {
  for (const code of [...contract.never_fallback, "ECONNRESET"]) {
    const peer = await server((_operation, reply) => reply(null, code));
    try {
      await assert.rejects(
        rpc(peer.endpoint, identity, { method: "status" }, 500),
        (error) => error.code === code && !error.unavailable,
      );
    } finally {
      await peer.close();
    }
  }
});

test("out-of-range integers fail locally instead of impersonating transport loss", async () => {
  const seen = [];
  const peer = await server((operation, reply) => {
    seen.push(operation);
    reply({ available: true });
  });
  try {
    const rejected = [
      1e20, // JSON.stringify emits 100000000000000000000
      2 ** 64,
      -(2 ** 63), // JSON.stringify emits -9223372036854776000, below i64
      JSON.rawJSON("18446744073709551616"),
      JSON.rawJSON("-9223372036854775809"),
      { a: { b: [1, 1.5, JSON.rawJSON("18446744073709551616")] } },
      { "k\\": JSON.rawJSON("18446744073709551616") },
    ];
    for (const n of rejected) {
      await assert.rejects(
        rpc(peer.endpoint, identity, { method: "status", input: { n } }, 500),
        (error) => error.code === "sdk_input_invalid" && !error.unavailable && !error.requestSent,
      );
    }
    assert.equal(seen.length, 0);
    const accepted = [
      JSON.rawJSON("-9223372036854775808"),
      JSON.rawJSON("9223372036854775807"),
      JSON.rawJSON("9223372036854775808"),
      JSON.rawJSON("18446744073709551615"),
      2 ** 63,
      0,
      -0,
      JSON.rawJSON("-0"),
      1.0,
      1e21,
      1e-20,
      -1e30,
      1.7976931348623157e308,
      "18446744073709551616",
      { "18446744073709551616": "9223372036854775808" },
      { a: { b: [1, 1.5, JSON.rawJSON("18446744073709551615"), "999999999999999999999999"] } },
      'q"18446744073709551616"',
      "b\\",
      '\\"18446744073709551616',
    ];
    for (const n of accepted) {
      const response = await rpc(peer.endpoint, identity, { method: "status", input: { n } }, 500);
      assert.deepEqual(response.result, { available: true });
    }
    assert.equal(seen.length, accepted.length);
  } finally {
    await peer.close();
  }
});

test("integer scan matches the Service token rule", () => {
  const cases = [
    ['{"n":-0}', true],
    ['{"n":0}', true],
    ["[-9223372036854775808]", true],
    ["[-9223372036854775809]", false],
    ["[9223372036854775807,9223372036854775808]", true],
    ["[18446744073709551615]", true],
    ["[18446744073709551616]", false],
    ["[1E+20,1e+20,1e-20,-1e30,1.0,1.7976931348623157e308]", true],
    ["[100000000000000000000.0,1000000000000000000000e0]", true],
    ['{"18446744073709551616":"9223372036854775808"}', true],
    ['{"a\\"":18446744073709551616}', false],
    ['{"a\\\\":18446744073709551616}', false],
    ['{"a":"\\"18446744073709551616\\""}', true],
  ];
  for (const [frame, expected] of cases) assert.equal(integersFit(Buffer.from(frame)), expected, frame);
});

test("lone surrogates fail locally instead of impersonating transport loss", async () => {
  const seen = [];
  const peer = await server((operation, reply) => {
    seen.push(operation);
    reply({ available: true });
  });
  try {
    for (const n of ["x\ud800", "\udcff", "a\udc00\ud800b", { "\ud800k": 1 }, ["ok", "\ud83d"]]) {
      await assert.rejects(
        rpc(peer.endpoint, identity, { method: "status", input: { n } }, 500),
        (error) => error.code === "sdk_input_invalid" && !error.unavailable && !error.requestSent,
      );
    }
    assert.equal(seen.length, 0);
    const accepted = ["\u{1F600}", "\ud83d\ude00", "\\ud800", "\\\u{1F600}", "x\u00e9", "\uffff", JSON.rawJSON('"\\ud83d\\ude00"')];
    for (const n of accepted) {
      const response = await rpc(peer.endpoint, identity, { method: "status", input: { n } }, 500);
      assert.deepEqual(response.result, { available: true });
    }
    assert.equal(seen.length, accepted.length);
  } finally {
    await peer.close();
  }
});

test("surrogate scan matches strict JSON escapes", () => {
  const cases = [
    ['["\\ud83d\\ude00"]', true],
    ['["\\uD83D\\uDE00"]', true],
    ['["\\ud83d"]', false],
    ['["\\ude00"]', false],
    ['["\\ude00\\ud83d"]', false],
    ['["\\ud83d","\\ude00"]', false],
    ['["\\ud83d\\ud83d\\ude00"]', false],
    ['["\\\\ud83d"]', true],
    ['["\\\\\\ud83d"]', false],
    ['{"\\udcff":1}', false],
    ['["\\u00e9\\uffff"]', true],
  ];
  for (const [frame, expected] of cases) assert.equal(surrogatesPaired(Buffer.from(frame)), expected, frame);
});

test("lost registration response is recovered by query without a second registration", async () => {
  const operations = [];
  const handle = { binding: { instance_id: "test-instance" } };
  const peer = await server((operation, reply, socket) => {
    if (operation.method === "status")
      return reply({ sdk_protocol: contract.sdk_protocol });
    const action = operation.command.action;
    operations.push(action);
    if (action === "register_sdk") return socket.destroy();
    if (action === "query")
      return reply({
        state: "pending_ready",
        handle,
        policy_revision: "r",
        routes: { events: {}, hooks: [] },
      });
    reply({ state: action === "ready" ? "ready" : "released", handle });
  });
  const instance = new Instance({
    endpoint: peer.endpoint,
    target: "app",
    capabilities: {},
    availability: "native_fallback",
    install: () => true,
  });
  try {
    assert.equal(await instance.connect(), false);
    assert.equal(await instance.connect(), true);
    assert.deepEqual(operations, ["register_sdk", "query", "ready"]);
    assert.throws(() => {
      instance.options.availability = "required";
    }, TypeError);
  } finally {
    await instance.close();
    await peer.close();
  }
});

test("timeout sends once and ignores late replies; cancellation remains cancellation", async () => {
  let requests = 0;
  const timers = [];
  const peer = await server((_operation, reply) => {
    requests++;
    timers.push(setTimeout(() => reply({ late: true }), 100));
  });
  try {
    await assert.rejects(
      rpc(peer.endpoint, identity, { method: "status" }, 20),
      (error) => error.unavailable,
    );
    const controller = new AbortController();
    const reason = new Error("user cancelled");
    const pending = rpc(
      peer.endpoint,
      identity,
      { method: "status" },
      500,
      controller.signal,
    );
    const timer = setTimeout(() => controller.abort(reason), 20);
    await assert.rejects(pending, (error) => error === reason);
    clearTimeout(timer);
    await new Promise((resolve) => setTimeout(resolve, 120));
    assert.equal(requests, 2);
  } finally {
    timers.forEach(clearTimeout);
    await peer.close();
  }
});

test("deferred Task release tolerates unacknowledged lease expiry and rejects post-ack loss", async () => {
  let nextId = 0;
  const peer = await server((operation, reply) => {
    if (operation.method === "status")
      return reply({ sdk_protocol: contract.sdk_protocol });
    if (operation.method === "registration") {
      if (operation.command.action === "register_sdk")
        return reply({
          state: "pending_ready",
          handle: { binding: { instance_id: "root" } },
          policy_revision: "r",
          routes: { events: {}, hooks: [] },
        });
      return reply({ state: "ready" });
    }
    if (operation.method === "open_scope")
      return reply({ instance_id: `scope-${++nextId}` });
    if (operation.method === "scope_policy")
      return reply({ events: {}, hooks: [] });
    if (operation.method === "acknowledge_scope") return reply({});
    if (operation.method === "release_instance") {
      if (operation.instance_id === "root") return reply({});
      return reply(null, "unknown_instance");
    }
    reply({});
  });
  const instance = new Instance({
    endpoint: peer.endpoint,
    target: "app",
    capabilities: {},
    availability: "required",
    install: () => true,
  });
  try {
    assert.equal(await instance.connect(), true);
    const unacknowledged = await instance.task({ deferAcknowledgement: true });
    await unacknowledged.close();

    const acknowledged = await instance.task({ deferAcknowledgement: true });
    await acknowledged.acknowledge();
    await assert.rejects(
      acknowledged.close(),
      (error) => error.code === "unknown_instance",
    );
    instance.tasks.delete(acknowledged);
  } finally {
    instance.tasks.clear();
    await instance.close().catch(() => {});
    await peer.close();
  }
});

test("presenter retries poll failures and retains the active request", { timeout: 4000 }, async () => {
  const controller = new AbortController();
  const request = { requestId: "held" };
  const active = [];
  let polls = 0, shown = 0, resolveDecision;
  const decision = new Promise((resolve) => { resolveDecision = resolve; });
  const peer = await server((op, reply, socket) => {
    if (op.method === "approval_reply") {
      assert.equal(op.response.decision, "reject_once");
      reply({ accepted: true });
      return;
    }
    active.push(op.active);
    polls++;
    if (polls === 1) {
      // The Service selected a live request but the first nonempty frame was cut short.
      const body = Buffer.from(JSON.stringify({ result: { request, cancelled: [] } }));
      const length = Buffer.alloc(4);
      length.writeUInt32BE(body.length);
      return socket.end(Buffer.concat([length, body.subarray(0, -1)]));
    }
    if (polls === 3) return reply(null, "connection_limit");
    if (polls === 5) setImmediate(() => resolveDecision("reject_once"));
    if (polls === 6) controller.abort();
    reply({ request: polls === 2 || polls === 4 ? request : null, cancelled: [] });
  });
  try {
    await assert.rejects(presentApprovals(peer.endpoint, identity, "owner", () => {
      shown++;
      return decision;
    }, controller.signal), () => controller.signal.aborted);
    assert.deepEqual(active, [[], [], ["held"], ["held"], ["held"], []]);
    assert.equal(shown, 1);
  } finally {
    controller.abort();
    await peer.close();
  }
});
