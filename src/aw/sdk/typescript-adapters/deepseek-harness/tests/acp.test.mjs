import assert from "node:assert/strict";
import test from "node:test";
import { openDeepSeekAcpSession } from "../src/acp.mjs";

test("an undefined session ID opens a new session", async () => {
  const agent = { async request(method) {
    assert.equal(method, "session/new");
    return { sessionId: "created" };
  } };
  const active = await openDeepSeekAcpSession(agent, {}, { cwd: "/work", mcpServers: [], sessionId: undefined });
  assert.equal(active.sessionId, "created");
});

test("failed native close is shared and emits no observation", async () => {
  const failure = new Error("native flush failed");
  const methods = [];
  const agent = { async request(method) {
    methods.push(method);
    if (method === "session/new") return { sessionId: "live" };
    throw failure;
  } };
  let observations = 0;
  const active = await openDeepSeekAcpSession(agent, { sessionEnd() { observations++; } }, {});
  const first = active.close();
  assert.equal(active.close(), first);
  await assert.rejects(first, failure);
  assert.deepEqual(methods, ["session/new", "session/close"]);
  assert.equal(observations, 0);
});

test("observer failure preserves the acknowledged native close", async () => {
  const receipt = {};
  const agent = { async request(method) { return method === "session/resume" ? { configOptions: [] } : receipt; } };
  const observer = { async sessionEnd() { throw new Error("transport unavailable"); } };
  const active = await openDeepSeekAcpSession(agent, observer, { sessionId: "restored" });
  assert.equal(await active.close(), receipt);
});


test("close retains the session ID sent in the resume request", async () => {
  const ids = [];
  const agent = { async request(method, params) {
    await Promise.resolve();
    ids.push([method, params.sessionId]);
    return {};
  } };
  const params = { sessionId: "original" };
  const opening = openDeepSeekAcpSession(agent, { async sessionEnd() {} }, params);
  params.sessionId = "other";
  await (await opening).close();
  assert.deepEqual(ids, [["session/resume", "original"], ["session/close", "original"]]);
});
