/** Application-owned Cordis profile: one protected AW Task spans a native Agent run. */

import { createRequire } from "node:module";
import { createInterface } from "node:readline";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";
import { boot, loadProfileDirectory } from "@deepseek-ai/dsh-app-boot";
import { createUserMessage, LlmAdapter } from "@deepseek-ai/dsh-llm";
import { SessionId } from "@deepseek-ai/dsh-session";

const require = createRequire(import.meta.url);
const profile = join(dirname(new URL(import.meta.url).pathname), "dsh-profile");
const anchor = require.resolve("@deepseek-ai/dsh/package.json");
const { layers, skippedBundles } = loadProfileDirectory(
  "fixture",
  profile,
  anchor,
);
if (skippedBundles.length) throw new Error("Cordis bundle unavailable");

let bridge;
if (process.env.AW_CONFIG) {
  const { createDeepSeekBridge } =
    await import("@anolisa/aw-sdk-deepseek-harness");
  bridge = await createDeepSeekBridge({
    configFile: process.env.AW_CONFIG,
    descriptorFile: process.env.AW_DESCRIPTOR,
    attachTimeoutMs: 15000,
  });
}
let current;
const emit = (row) => process.stdout.write(JSON.stringify(row) + "\n");

const outputs = [];
class GatewayModel extends LlmAdapter {
  async *stream({ messages }) {
    const results = messages
      .filter((m) => m.role === "tool")
      .flatMap((m) => m.content.map((block) => block.text));
    const first = messages.every((m) => m.role !== "assistant");
    if (!first) outputs.push(results);
    const block = first
      ? {
          type: "tool-call",
          id: "fixture",
          name: "bash",
          arguments: JSON.stringify({
            command: "/bin/cat fixture.txt",
            description: "Read fixture",
          }),
        }
      : { type: "text", text: "DONE" };
    yield { type: "block-start", index: 0, blockType: block.type };
    yield { type: "block-end", index: 0, block };
    yield { type: "usage", usage: { inputTokens: 1, outputTokens: 1 } };
    yield { type: "finish", reason: { kind: first ? "tool-calls" : "stop" } };
  }
}

const integration = {
  name: "fixture-model",
  inject: ["llm", "tools"],
  apply(ctx) {
    ctx.llm.registerAdapter(["deepseek-official"], new GatewayModel());
  },
};
const disabled = [
  "plugin-manager",
  "tool-plugin-manager",
  "hmr",
  "config-editor",
  "settings",
  "deepseek-account",
  "llm-deepseek",
  "llm-deepseek-account",
  "session-title-llm",
  "typert-gateway",
  "remote-access",
  "session-telemetry-otel",
  "tool-pwsh",
];
const context = await boot(
  "fixture",
  join(profile, "cordis.yml"),
  [
    ...layers.flatMap((layer) => layer.patches),
    ...disabled.map((id) => ({ id, disabled: true })),
  ],
  async (ctx) => {
    ctx.plugin(integration);
    if (bridge) ctx.plugin(bridge.plugin);
  },
  pathToFileURL(anchor).href,
);
try {
  if (bridge && !context.awDeepseek)
    throw new Error("AW Cordis plugin inactive");
  emit({ type: "ready", pid: process.pid, tools: "native" });
  const input = createInterface({ input: process.stdin });
  for await (const line of input) {
    current = JSON.parse(line);
    if (current.method === "shutdown") break;
    const cwd = process.cwd();
    const sid = SessionId(current.sessionId);
    const handle = await context.agents.create({
      sessionId: sid,
      meta: { cwd },
      agentOptions: { provider: "deepseek-official", model: current.model },
    });
    const work = async () => {
      if (process.env.MEASURE_STARTUP) {
        emit({ type: "session" });
        return;
      }
      handle.agent.followup(
        createUserMessage({
          content: [
            { type: "text", text: "Use the bash tool once, then reply DONE." },
          ],
          source: { kind: "user" },
        }),
      );
      do {
        await handle.agent.whenIdle();
      } while (await context.subagents?.waitForChildren(handle.agent));
      await context.sessions.flush(handle.agent.session);
    };
    try {
      if (bridge)
        await bridge.runTask(sid, work, {
          cwd,
          signal: AbortSignal.timeout(90000),
        });
      else await work();
      emit({ type: "done", outputs });
    } finally {
      await handle.dispose();
    }
  }
} finally {
  await context.fiber.dispose();
}
