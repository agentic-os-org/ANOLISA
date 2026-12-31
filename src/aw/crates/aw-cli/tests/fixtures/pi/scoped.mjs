/** Preserve the native callback result through a mismatched final compression step. */
import { writeFileSync } from "node:fs";
import { join } from "node:path";

const nativeResult = {
  content: [{ type: "text", text: "native result", metadata: { retained: true } }],
  ...(process.env.PI_PAIRED ? { structuredContent: { output: "native result", lines: 1 } } : {}),
  details: { exitCode: 17, source: "native" },
  usage: { units: 3 },
  terminate: false,
  isError: process.env.PI_SCOPE_ERROR === "1",
};

export async function createSession({ sdk }) {
  const session = new sdk.AgentSession();
  session.agent.beforeToolCall = async () => {
    if (process.env.PI_NATIVE_DENY === "1")
      return { block: true, reason: "native permission denied" };
  };
  session.agent.afterToolCall = async () => structuredClone(nativeResult);
  return { session };
}

export async function run(session) {
  const context = {
    toolCall: { id: "call-1", name: "test" },
    args: { ...(process.env.LARGE_TOOL_INPUT && { padding: "x".repeat(600000) }), command: "fixture" },
    result: { content: [{ type: "text", text: "original" }], details: {} },
    isError: false,
  };
  const denied = await session.agent.beforeToolCall(context);
  let result;
  if (!denied?.block) {
    writeFileSync(join(process.env.FAKE_ROOT, "side-effect"), "yes");
    result = await session.agent.afterToolCall(context);
  }
  if (process.env.WAIT_FOR_SHADOW) {
    const { statSync } = await import("node:fs");
    const deadline = Date.now() + 5000;
    while (!statSync(process.env.WAIT_FOR_SHADOW, { throwIfNoEntry: false })?.size && Date.now() < deadline)
      await new Promise(resolve => setTimeout(resolve, 10));
  }
  console.log(JSON.stringify({ denied: denied?.block === true, result, expected: nativeResult }));
}
