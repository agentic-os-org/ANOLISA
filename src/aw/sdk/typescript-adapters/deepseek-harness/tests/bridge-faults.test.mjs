/** Native Bridge requests keep running when AW faults; only unverifiable tools are refused. */
import assert from "node:assert/strict";
import test from "node:test";
import net from "node:net";
import { once } from "node:events";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { setTimeout as delay } from "node:timers/promises";
import { createDeepSeekBridge } from "../src/index.mjs";

const hooks = [{ event: "tool.after", step: "redact", event_tools: ["secret"], on_error: "withhold_result", budget_ms: 1000 }];
const routes = { events: { "tool.after": {} }, hooks };

/** One-reply-per-connection AW Service fake with a cooperative attach intent. */
async function service(directory, { protocol = "aw-sdk/v1" } = {}) {
  const state = { protocol, generation: "g1", requests: [], acks: [], intent: undefined, sequence: 0 };
  const handle = { binding: { instance_id: "root" }, key: "root" };
  const reply = (request) => {
    const { method, command } = request.operation;
    state.requests.push(command?.action ? `${method}/${command.action}` : method);
    if (request.identity && request.identity.generation !== state.generation) return {};
    switch (method) {
      case "status":
        return { sdk_protocol: state.protocol, sdk_control_protocol: "aw-sdk-control/v1" };
      case "sdk_control":
        if (command.action === "poll") return { application_id: "app", request: state.intent ?? null };
        if (command.action === "acknowledge") {
          state.acks.push(command.error);
          state.intent = undefined;
        }
        return {};
      case "registration":
        if (command.action === "register_sdk") return { state: "pending_ready", handle, policy_revision: "r1", routes };
        return { state: command.action === "release" ? "released" : "ready", handle };
      case "open_scope":
        return { instance_id: `scope-${++state.sequence}` };
      case "scope_policy":
        return routes;
      default:
        return {};
    }
  };
  const endpoint = join(directory, "aw.sock");
  const listener = net.createServer(socket => {
    let data = Buffer.alloc(0);
    socket.on("error", () => {});
    socket.on("data", chunk => {
      data = Buffer.concat([data, chunk]);
      if (data.length < 4 || data.length < data.readUInt32BE(0) + 4) return;
      const result = reply(JSON.parse(data.subarray(4)));
      const body = Buffer.from(JSON.stringify({
        api_version: "aw-service/v1alpha7",
        identity: { generation: state.generation, config_revision: "c" }, result, error: null,
      }));
      const size = Buffer.alloc(4);
      size.writeUInt32BE(body.length);
      socket.end(Buffer.concat([size, body]));
    });
  });
  listener.listen(endpoint);
  await once(listener, "listening");
  await chmod(endpoint, 0o600);
  return Object.assign(state, {
    attach(id) { state.intent = { request_id: id, state: "pending", intent: "attach" }; },
    close: () => new Promise(resolve => listener.close(resolve)),
  });
}

async function bridge(directory, endpoint) {
  const executable = join(directory, "aw");
  const document = { target: "app", input_enabled: false, target_requires_service: true,
    daemon: { endpoint, state_dir: "auto" } };
  await writeFile(executable, `#!/bin/sh\ncat <<'EOF'\n${JSON.stringify(document)}\nEOF\n`, { mode: 0o700 });
  const created = await createDeepSeekBridge({ configFile: join(directory, "aw.json"), executable, attachTimeoutMs: 100 });
  const handlers = new Map();
  const slot = { current: null };
  let cleanup;
  created.plugin.apply({
    on(event, fn) { handlers.set(event, fn); return () => handlers.delete(event); },
    tools: { [Symbol.for("aw.deepseek.resultGate")]: slot, guard: () => () => {} },
    effect(fn) { cleanup = fn(); },
    provide() {},
  });
  const tool = async (session, name) => {
    const exec = { token: {}, agent: { id: session }, name, callId: `${name}-${Math.random()}`, arguments: {} };
    const decision = await handlers.get("tools/pre-execute")(exec, async () => ({ kind: "allow" }));
    return { exec, decision: decision.kind };
  };
  return { ...created, gate: () => slot.current, tool, dispose: () => cleanup() };
}

async function until(check) {
  for (let i = 0; i < 300 && !check(); i++) await delay(10);
  assert(check(), "fixture deadline");
}

async function faultRuns(t, prepare) {
  const output = t.mock.method(process.stderr, "write", () => true);
  const directory = await mkdtemp(join(tmpdir(), "aw-ds-faults-"));
  const fixture = await prepare(directory);
  const host = await bridge(directory, fixture.endpoint);
  try {
    await fixture.ready?.(host);
    let work = 0;
    for (const session of ["first", "second"]) {
      const reply = await host.runTask(session, async () => {
        work++;
        // Policy is unknown for this Task: refuse every tool locally.
        assert.equal((await host.tool(session, "plain")).decision, "deny");
        assert.equal((await host.tool(session, "secret")).decision, "deny");
        return `reply-${session}`;
      });
      assert.equal(reply, `reply-${session}`);
    }
    assert.equal(work, 2);
    return { fixture, output: output.mock.calls.map(call => String(call.arguments[0])) };
  } finally {
    await host.dispose();
    await fixture.close?.();
    await rm(directory, { recursive: true, force: true });
  }
}

test("a missing Service lets both native Bridge requests reply", async t => {
  const { output } = await faultRuns(t, async directory => ({ endpoint: join(directory, "missing.sock") }));
  assert(output.includes("AW attachment unavailable for this task\n"));
  assert(!output.some(line => line.startsWith("AW attachment degraded")));
});

test("an incompatible Service before any policy lets both native Bridge requests reply", async t => {
  const { fixture, output } = await faultRuns(t, async directory => {
    const fake = await service(directory, { protocol: "aw-sdk/v0" });
    return Object.assign(fake, { endpoint: join(directory, "aw.sock"), async ready() {
      fake.attach("first-intent");
      await until(() => fake.acks.length === 1);
    } });
  });
  assert.deepEqual(fixture.acks, ["sdk_protocol_version"]);
  assert(!fixture.requests.includes("registration/register_sdk"));
  assert.equal(output.filter(line => line === "AW attachment degraded; cause=sdk_protocol_version\n").length, 1);
});

test("a learned Task keeps its contract when the Service turns incompatible", async t => {
  let learned = 0;
  const { fixture, output } = await faultRuns(t, async directory => {
    const fake = await service(directory);
    return Object.assign(fake, { endpoint: join(directory, "aw.sock"), async ready(host) {
      fake.attach("attach");
      await until(() => fake.acks.length === 1);
      assert.equal(await host.runTask("learned", async () => {
        learned++;
        const callbacks = () => fake.requests.filter(request => request === "sdk_callback").length;
        // Unmatched tools skip AW entirely; the matched one starts before the fault.
        assert.equal((await host.tool("learned", "plain")).decision, "allow");
        const secret = await host.tool("learned", "secret");
        assert.equal(secret.decision, "allow");
        assert.equal(callbacks(), 0);
        fake.generation = "g2";
        fake.protocol = "aw-sdk/v0";
        const result = await host.gate().after(secret.exec, { isError: false, content: [{ type: "text", text: "private" }] });
        assert.equal(result.content[0].text, "AW withheld the tool result");
        assert.equal((await host.tool("learned", "plain")).decision, "allow");
        assert.equal((await host.tool("learned", "secret")).decision, "deny");
        assert.equal(callbacks(), 1);
        return "reply-learned";
      }), "reply-learned");
      fake.attach("reattach");
      await until(() => fake.acks.length === 2);
    } });
  });
  assert.equal(learned, 1);
  assert.deepEqual(fixture.acks, [null, "sdk_protocol_version"]);
  // A permanent error waits for a new intent instead of retrying registration.
  const registrations = fixture.requests.filter(request => request === "registration/register_sdk").length;
  await delay(300);
  assert.equal(fixture.requests.filter(request => request === "registration/register_sdk").length, registrations);
  assert.equal(registrations, 1);
  assert.equal(output.filter(line => line === "AW attachment degraded; cause=sdk_protocol_version\n").length, 1);
});
