import assert from "node:assert/strict";
import { Instance } from "@anolisa/aw-sdk";
import { LanguageSource } from "@anolisa/aw-sdk/sources";

// Registration and Scope opening can each discover two Providers with 2 s deadlines.
const RPC_TIMEOUT_MS = 5000;
const capabilities = {
  adapter: "sdk",
  version: "aw-hook-source/v1",
  entrypoint: "application",
  events: {
    "model.before_request": ["observe", "block"],
    "compact.before": ["observe"],
    "session.start": ["observe"],
    "turn.stop": ["observe", "block"],
    "session.end": ["observe"],
    "input.submit": ["observe", "block"],
    "tool.before": ["observe", "block"],
    "tool.after": ["observe"],
  },
};
const instance = new Instance({
  endpoint: process.argv[2],
  target: "app",
  timeoutMs: RPC_TIMEOUT_MS,
  availability: "required",
  capabilities,
  install: (routes) =>
    routes.hooks.every(
      (h) => Object.hasOwn(capabilities.events, h.event) && !h.replace_result,
    ),
});
async function main() {
  if (process.env.AW_SEMANTIC_EMPTY === "1") {
    try {
      assert.equal(await instance.connect(), true);
      const task = await instance.task();
      try {
        const payload = {
          session_id: "session",
          call_id: "empty",
          name: "bash",
          input: {},
        };
        for (const event of ["tool.before", "tool.after"]) {
          assert.deepEqual(
            await task.emit(event, {
              ...payload,
              ...(event === "tool.after" ? { result: "done" } : {}),
            }),
            { decision: "continue", coverage: "checked" },
          );
        }
      } finally {
        await task.close();
      }
    } finally {
      await instance.close();
    }
    return;
  }
  let task;
  try {
    assert.equal(await instance.connect(), true);
    const source = new LanguageSource(instance);
    await source.withSession({ sessionId: "restored" }, async (session) => {
      for (const sessionEpoch of ["first-open", "resumed"]) {
        await session.sessionStart({ sessionEpoch });
        await session.compactBefore("manual", {
          id: sessionEpoch,
          context: { scope: "history", messages: [{text: "private-" + sessionEpoch}] },
        });
        await session.sessionEnd("owner_closed", { sessionEpoch });
        await assert.rejects(session.sessionEnd("owner_closed", { sessionEpoch }),
          error => ["native_event_closed", "step_unknown_or_claimed"].includes(error.code));
      }
    });
    await source.withSession({ sessionId: "model" }, async (session) => {
      for (const [index, model] of ["allowed", "fault", "denied", "allowed"].entries()) {
        const body = '{"model": "' + model + '", "input": "测试"}';
        const result = await session.beforeModelRequest({
          requestId: "logical", attempt: index + 1, api: "responses", model, body,
        });
        assert.equal(result.coverage, "checked");
        if (result.decision === "continue") {
          const response = await fetch(process.argv[3], { method: "POST", body });
          assert.equal(response.status, 204);
        } else assert.equal(result.decision, "block");
      }
    });
    await source.close();
    task = await instance.task();
    assert.deepEqual(await task.emit("session.start", { session_id: "session" }),
      { decision: "continue", coverage: "checked" });
    assert.deepEqual(
      await task.emit("input.submit", {
        session_id: "session",
        turn_id: "turn",
        text: "deny",
      }),
      { decision: "block", coverage: "checked" },
    );
    let executions = 0;
    for (const command of ["deny", "allow"]) {
      const payload = {
        session_id: "session",
        call_id: command,
        name: "bash",
        input: { command },
      };
      const reply = await task.emit("tool.before", payload);
      assert.equal(reply.coverage, "checked");
      if (reply.decision === "continue") {
        executions++;
        assert.deepEqual(
          await task.emit("tool.after", { ...payload, result: "done" }),
          { decision: "continue", coverage: "checked" },
        );
      }
    }
    assert.equal(executions, 1);
    await assert.rejects(
      task.emit("tool.before", {
        session_id: "session",
        call_id: "bad",
        name: "bash",
        input: {},
        instance_id: "foreign",
      }),
      { code: "sdk_input_invalid" },
    );
    await assert.rejects(task.emit("agent.end", {}), {
      code: "semantic_event_unavailable",
    });
    assert.deepEqual(await task.emit("turn.stop", {
      session_id: "session", turn_id: "turn", reason: "timeout",
    }), { decision: "block", coverage: "checked" });
    assert.deepEqual(await task.emit("session.end", {
      session_id: "session", reason: "cancelled",
    }), { decision: "continue", coverage: "checked" });
  } finally {
    await task?.close();
    await instance.close();
  }
  const inflated = new Instance({
    endpoint: process.argv[2],
    target: "app",
    timeoutMs: RPC_TIMEOUT_MS,
    availability: "required",
    install: () => true,
    capabilities: {
      ...capabilities,
      events: {
        ...capabilities.events,
        "tool.after": ["observe", "block"],
      },
    },
  });
  try {
    await assert.rejects(inflated.connect(), { code: "binding_preflight" });
  } finally {
    await inflated.close();
  }
}
await main();
