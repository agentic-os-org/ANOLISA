import test from "node:test";
import assert from "node:assert/strict";
import { fakeSource } from "./source-fixture.mjs";
import { sourceCapabilities } from "../src/sources.mjs";

test("language sources preserve terminal reasons and return the stop decision", async () => {
  const events = ["session.start", "turn.stop", "session.end"];
  assert.deepEqual(sourceCapabilities(events).events["turn.stop"], ["observe", "block"]);
  const { source, tasks } = fakeSource(async (event, payload) => ({
    decision: event === "turn.stop" && payload.reason === "timeout" ? "block" : "continue",
    coverage: "checked",
  }), { events });
  await source.withSession({ sessionId: "session" }, async (session) => {
    assert.equal((await session.sessionStart()).decision, "continue");
    assert.equal((await session.turnStop("turn", "timeout", { attemptId: "retry" })).decision, "block");
    await session.sessionEnd("cancelled");
  });
  assert.deepEqual(tasks[0].events, [
    ["session.start", { session_id: "session" }],
    ["turn.stop", { session_id: "session", turn_id: "turn", reason: "timeout", attempt_id: "retry" }],
    ["session.end", { session_id: "session", reason: "cancelled" }],
  ]);
});

test("model requests require an explicit immutable body and a safe attempt number", async () => {
  const event = "model.before_request";
  assert.equal(sourceCapabilities().events[event], undefined);
  const { source, tasks } = fakeSource(async () => ({
    decision: "block", coverage: "checked",
  }), { events: [event] });
  await source.withSession({ sessionId: "session" }, async (session) => {
    const options = {
      requestId: "logical", attempt: 1, api: "chat-completions", model: "test", body: "{}", turnId: "turn",
    };
    for (const bad of [{ attempt: 0 }, { attempt: 2 ** 53 }, { body: Buffer.from("{}") }, { api: "custom" }])
      await assert.rejects(session.beforeModelRequest({ ...options, ...bad }), { code: "invalid_model_request" });
    await assert.rejects(session.beforeModelRequest({ ...options, signal: AbortSignal.abort() }),
      { name: "AbortError" });
    assert.equal((await session.beforeModelRequest(options)).decision, "block");
  });
  assert.equal(tasks[0].events.length, 1);
  const [[name, payload]] = tasks[0].events;
  assert.equal(name, event);
  assert.equal(payload.turn_id, "turn");
  assert.equal(payload.model_request.body, undefined);
});
