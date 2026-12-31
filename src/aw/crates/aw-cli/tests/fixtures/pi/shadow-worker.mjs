/** Drive real scoped registration, callback failure, retirement and a later denial. */
import assert from "node:assert/strict";

export async function createSession({ sdk, cwd }) {
  const session = new sdk.AgentSession(cwd);
  const agent = session.agent;
  agent.streamFunction = (name, size) => ({ result: () => ({
    stopReason: "toolUse", content: [{ type: "toolCall", name,
      arguments: { text: name === "test" ? "x".repeat(size) : "small" } }],
  }) });
  session.prompt = async (name, size = 600000) => {
    const stream = await agent.streamFunction(name, size);
    const [toolCall] = (await stream.result()).content;
    const context = { toolCall, args: toolCall.arguments, result: { content: [] } };
    const decision = await agent.beforeToolCall(context);
    if (name === "bash") assert.equal(decision?.block, true);
    else {
      assert.equal(decision, undefined);
      await agent.afterToolCall(context);
    }
  };
  return { session };
}

export async function runWorker({ createSession }) {
  const task = await createSession({ cwd: process.cwd() });
  try {
    await task.session.prompt("test");
    // The arguments fit, but adding the Scope handle exceeds the CLI limit.
    await task.session.prompt("test", 1048550);
    await task.session.prompt("bash");
    await task.session.prompt("other");
  } finally {
    await task.close();
  }
  console.log(JSON.stringify({ completed: true }));
}
