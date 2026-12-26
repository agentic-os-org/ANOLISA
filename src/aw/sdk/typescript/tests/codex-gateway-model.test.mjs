import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { mkdtemp, rm } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { createServer } from "node:http";
import test from "node:test";
import { createCodexResponsesSender } from "../src/codex-gateway.mjs";
import { LanguageSource, SourceDenied } from "../src/sources.mjs";
import { BINARY, startPolicy } from "./source-mutation-fixture.mjs";
import { fakeSource } from "./source-fixture.mjs";

const events = ["model.before_request"];
const checked = { decision: "continue", coverage: "checked" };
const thread = { threadId: "thread" };
const payload = model => ({
  model,
  input: [{ type: "function_call_output", call_id: "call", output: "private-测试" }],
});

async function loopback(t) {
  const received = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    received.push({ url: req.url, body: Buffer.concat(chunks) });
    res.writeHead(req.url === "/primary" ? 503 : 200).end();
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const dispatch = route => async (body, counts) => {
    assert.deepEqual(counts, { scanned: 1, changed: 1 });
    const response = await fetch(`http://127.0.0.1:${server.address().port}/${route}`,
      { method: "POST", body, redirect: "error", signal: AbortSignal.timeout(3000) });
    return response.status;
  };
  return { received, dispatch };
}

test("Responses checks the exact scrubbed bytes and stops a prohibited fallback", async t => {
  const { received, dispatch } = await loopback(t);
  const request = payload("primary");
  const scrub = text => text.replace("private", "[filtered]");
  const { source, tasks } = fakeSource(async (_, { model_request }) => {
    request.model = "changed";
    request.input[0].output = "changed";
    return model_request.model === "denied" ? { ...checked, decision: "block" } : checked;
  }, { events });
  await source.withSession({ sessionId: thread.threadId }, async session => {
    const send = createCodexResponsesSender(session, { turnId: "turn" });
    assert.equal(await send(request, scrub, dispatch("primary"), thread), 503);
    await assert.rejects(send(payload("denied"), scrub, dispatch("fallback"), thread), {
      name: "SourceDenied", event: "model.before_request", sessionId: "thread", turnId: "turn",
    });
    await assert.rejects(send(payload("allowed"), scrub, assert.fail, thread), /active thread/);
    const next = createCodexResponsesSender(session, { turnId: "turn" });
    assert.equal(await next(payload("allowed"), scrub, dispatch("next"), thread), 200);
  });
  assert.deepEqual(received.map(r => r.url), ["/primary", "/next"]);
  assert.equal(received.filter(r => r.url === "/fallback").length, 0);
  const sends = tasks[0].events.map(([event, fields]) => {
    assert.equal(event, events[0]);
    assert.equal(fields.session_id, "thread");
    assert.equal(fields.turn_id, "turn");
    assert.equal(fields.model_request.api, "responses");
    assert.equal(JSON.stringify(fields).includes("private"), false);
    return fields.model_request;
  });
  assert.deepEqual(sends.map(s => [s.model, s.attempt]), [["primary", 1], ["denied", 2], ["allowed", 1]]);
  assert.equal(sends[0].request_id, sends[1].request_id);
  assert.notEqual(sends[0].request_id, sends[2].request_id);
  for (const [index, send] of [sends[0], sends[2]].entries()) {
    const { body } = received[index];
    assert.equal(JSON.parse(body).model, send.model);
    assert.equal(JSON.parse(body).input[0].output, "[filtered]-测试");
    assert.equal(createHash("sha256").update(body).digest("hex"), send.body_sha256);
  }
});

test("the Service model allowlist stops the second Responses endpoint", {
  skip: !BINARY, timeout: 20000,
}, async t => {
  const { received, dispatch } = await loopback(t);
  const root = await mkdtemp("/tmp/aw-codex-model-");
  let service, source;
  t.after(async () => {
    try {
      await source?.close();
    } finally {
      await service?.stop();
      await rm(root, { recursive: true, force: true });
    }
  });
  const provider = fileURLToPath(new URL("../../../../../providers/model-policy/provider.py", import.meta.url));
  service = await startPolicy(root, "responses", {
    "model.before_request": { enabled: true, required: true, steps: [
      { id: "allowlist", provider: "policy", operation: "check", effects: ["observe", "block"], on_error: "block" },
    ] },
  }, {
    policy: {
      protocol: "aw-provider/v1alpha2", timeout_ms: 2500, max_output_bytes: 4096,
      transport: { type: "stdio", location: "agent", argv: ["python3", provider] },
      config: { allow: { responses: ["primary"] } },
    },
  });
  source = LanguageSource.create({
    endpoint: service.endpoint, target: "app", events, availability: "required",
  });
  await source.connect();
  await source.withSession({ sessionId: thread.threadId }, async session => {
    const send = createCodexResponsesSender(session);
    const scrub = () => "[filtered]";
    assert.equal(await send(payload("primary"), scrub, dispatch("primary"), thread), 503);
    await assert.rejects(send(payload("denied"), scrub, dispatch("fallback"), thread), SourceDenied);
    const recovered = createCodexResponsesSender(session);
    assert.equal(await recovered(payload("primary"), scrub, dispatch("next"), thread), 200);
  });
  assert.deepEqual(received.map(r => r.url), ["/primary", "/next"]);
});

test("a failed credential filter permanently stops the sender", async t => {
  const { received, dispatch } = await loopback(t);
  const { source, tasks } = fakeSource(async () => checked, { events });
  await source.withSession({ sessionId: thread.threadId }, async session => {
    const send = createCodexResponsesSender(session);
    const fail = () => { throw new Error("filter failed"); };
    await assert.rejects(send(payload("primary"), fail, dispatch("primary"), thread), /scrubber unavailable/);
    await assert.rejects(send(payload("fallback"), () => "[filtered]", dispatch("fallback"), thread), /active thread/);
  });
  assert.deepEqual(tasks, []);
  assert.deepEqual(received, []);
});

test("concurrent controllers require their own authenticated thread", async () => {
  const { source, tasks } = fakeSource(async () => checked, { events });
  await Promise.all(["a", "b"].map(threadId => source.withSession({ sessionId: threadId }, async session => {
    const send = createCodexResponsesSender(session);
    await assert.rejects(send(payload("wrong"), String, assert.fail,
      { threadId: threadId === "a" ? "b" : "a" }), /active thread/);
    await send(payload(threadId), String, () => {}, { threadId });
  })));
  assert.equal(tasks.length, 2);
  for (const task of tasks) {
    assert.equal(task.events.length, 1);
    const [, fields] = task.events[0];
    assert.equal(fields.session_id, fields.model_request.model);
    assert.equal(fields.model_request.attempt, 1);
  }
});

test("missing coverage, cancellation and errors stop before dispatch", async () => {
  const controller = new AbortController();
  let sends = 0;
  const forward = () => sends++;
  for (const handler of [
    async () => ({ decision: "continue", coverage: "not_configured" }),
    async () => ({ decision: "continue", coverage: "unavailable" }),
    async () => { throw new Error("unavailable"); },
    async () => { controller.abort(); return checked; },
  ]) {
    const { source } = fakeSource(handler, { events });
    await source.withSession({ sessionId: thread.threadId }, async session => {
      const send = createCodexResponsesSender(session, { signal: controller.signal });
      await assert.rejects(send(payload("test"), String, forward, thread));
    });
  }
  assert.equal(sends, 0);
});
