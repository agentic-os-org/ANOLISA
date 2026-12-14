/** Run the pinned engine and managed Cordis plugin with an offline summary model. */
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";
import * as plugin from "../../../../aw-adapter/native/deepseek-harness/plugin.mjs";

const require = createRequire(resolve(process.argv[2], "package.json"));
const load = name => import(require.resolve("@deepseek-ai/" + name));
const { Context } = await load("cordis");
const { SessionStore } = await load("dsh-session");
const { default: LlmRuntime, LlmAdapter, createUserMessage, createAssistantMessage } = await load("dsh-llm");
const { default: Projection } = await load("dsh-session-projection");
const { default: TokenMeter } = await load("dsh-token-meter");
const { BasicCompactionEngine } = await load("dsh-compaction-basic");

for (const overflow of [false, true]) {
  const trigger = overflow ? "automatic" : "manual";
  test("native compaction/start before " + trigger + " summary", async t => {
    const root = await mkdtemp(join(tmpdir(), "aw-dsh-compact-"));
    const ctx = new Context();
    const previous = process.env.AW_NATIVE_CONFIG;
    t.after(async () => {
      if (previous === undefined) delete process.env.AW_NATIVE_CONFIG;
      else process.env.AW_NATIVE_CONFIG = previous;
      await rm(root, { recursive: true, force: true });
    });
    const executable = join(root, "record");
    await writeFile(executable, '#!/bin/sh\ncat >> "$(dirname "$0")/events"\necho >> "$(dirname "$0")/events"\n',
      { mode: 0o700 });
    process.env.AW_NATIVE_CONFIG = join(root, "aw.json");
    await writeFile(process.env.AW_NATIVE_CONFIG, JSON.stringify({
      executable, binding: "test", ready_path: join(root, "ready"), ready_token: "test",
      hooks: [{ event: "compact.before", step: "record", on_error: "report", budget_ms: 5000 }],
    }));
    ctx.provide("tools", { guard: () => () => {} });
    new LlmRuntime(ctx);
    new SessionStore(ctx);
    new Projection(ctx);
    new TokenMeter(ctx);
    const order = [];
    class Offline extends LlmAdapter {
      async resolveModel(provider, id) {
        return { provider, id, name: id, context: { contextWindow: 100000 } };
      }
      async *stream() {
        order.push("summary");
        yield { type: "block-start", index: 0, blockType: "text" };
        yield { type: "block-end", index: 0, block: { type: "text", text: "offline checkpoint" } };
        yield { type: "finish", reason: { kind: "stop" } };
      }
    }
    ctx.llm.registerAdapter(["mock"], new Offline());
    const engine = new BasicCompactionEngine(ctx, { auto: false });
    ctx.on("session/event", (_, event) => {
      if (event.type === "compaction/start") order.push(event.data.compactionId);
    });
    const fiber = await ctx.plugin(plugin);
    try {
      const session = ctx.sessions.create("native");
      const model = { provider: "mock", model: "mock" };
      for (let turn = 1; turn <= 2; turn++) {
        session.append("turn/start", { turn });
        session.append("user/message", createUserMessage({
          content: [{ type: "text", text: "older history ".repeat(200) }], source: { kind: "user" },
        }), { surfaceOp: "append" });
        session.append("step/start", { turn, step: 1 });
        if (turn === 1) session.append("request/header", { header: { config: model }, reason: "initial" });
        session.append("assistant/message", {
          stream: [], turn, step: 1, message: createAssistantMessage({
            content: [{ type: "text", text: "reply" }], source: model,
          }),
        }, { surfaceOp: "append" });
        session.append("step/end", { turn, step: 1 });
        session.append("turn/end", { turn, reason: { kind: "completed" } });
      }
      const signal = AbortSignal.timeout(10000);
      const agent = { session, options: model, runMaintenance: task => task(signal) };
      if (overflow) {
        session.append("turn/start", { turn: 3 });
        await engine.compactIfNeeded(agent, "context-overflow", signal);
      } else {
        await engine.compactNow(agent, signal);
      }
      assert.match(JSON.stringify(session.deriveMessages()), /offline checkpoint/);
    } finally {
      await fiber.dispose();
    }
    const event = JSON.parse(await readFile(join(root, "events"), "utf8"));
    assert.ok(event.compaction.id);
    assert.deepEqual(order, [event.compaction.id, "summary"]);
    assert.equal(event.compaction.trigger, trigger);
    assert.equal(event.turn_id, overflow ? "3" : undefined);
    assert.equal(event.session_id, "native");
  });
}
