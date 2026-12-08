/** Run the pinned Cordis plugin and ACP client against a real Service and Bash. */
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { appendFileSync, mkdirSync, existsSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { promisify } from "node:util";
import { createDeepSeekBridge } from "../../../../../sdk/typescript-adapters/deepseek-harness/src/index.mjs";
import { rpc } from "../../../../../sdk/typescript/src/transport.mjs";

const require = createRequire(resolve(process.env.AW_DSH_NPM, "package.json"));
const { client, methods, ndJsonStream } = await import(require.resolve("@agentclientprotocol/sdk"));
const nativeAcp = await import(require.resolve("@deepseek-ai/dsh-acp"));
const { LlmAdapter } = await import(require.resolve("@deepseek-ai/dsh-llm"));
const mode = process.env.AW_DSH_MODE;
const cases = JSON.parse(process.env.AW_DSH_CASES);
const events = JSON.parse(readFileSync("aw.json", "utf8")).spec.events;
const record = (file, row) => appendFileSync(file, JSON.stringify(row) + "\n");
const args = (id) =>
  '{ "command": "printf x >> marker-' +
  id +
  '", "description": "工作目录", "timeoutMs": 1000.5, "标记": "样例"' +
  (id === "duplicate-literal" ? ', "description": "other"' : "") +
  (id === "duplicate-escaped" ? ', "items": [{ "标签": 1, "\\u6807\\u7b7e": 2 }]' : "") +
  (id === "rounded" ? ', "计数": 9007199254740993' : "") +
  " }";

class Model extends LlmAdapter {
  async *stream({ messages }) {
    const tool = !messages.some((m) => m.role === "tool");
    const id = messages
      .filter((m) => m.role === "user")
      .flatMap((m) => m.content)
      .map((b) => b.text)
      .find((text) => cases.includes(text));
    assert(id);
    yield { type: "block-start", index: 0, blockType: tool ? "tool-call" : "text" };
    yield {
      type: "block-end",
      index: 0,
      block: tool
        ? { type: "tool-call", id: "same-call", name: "bash", arguments: args(id) }
        : { type: "text", text: "done" },
    };
    yield { type: "usage", usage: { inputTokens: 1, outputTokens: 1 } };
    yield { type: "finish", reason: { kind: tool ? "tool-calls" : "stop" } };
  }
}

export const name = "approval-acceptance";
export const inject = [...nativeAcp.inject, "approval", "workingDirectory", "tools"];
export function apply(ctx) {
  ctx.llm.registerAdapter(["deepseek-official"], new Model());
  ctx.on("tools/pre-execute", async (exec, next) => {
    const result = await next();
    if (result.kind !== "allow") return result;
    if (exec.arguments.command?.endsWith("policy-only")) return result;
    return exec.arguments.command?.endsWith("native-deny")
      ? { kind: "deny", reason: "Native denial" }
      : { kind: "ask", reason: "Native Bash confirmation" };
  });
  ctx.on("tools/execute", async (exec, next) => {
    if (exec.arguments.command?.endsWith("dispatch-change")) {
      mkdirSync("dispatch");
      await ctx.workingDirectory.set(exec.agent, resolve("dispatch"), exec.signal);
    }
    return next();
  });
  setImmediate(() =>
    run(ctx).then(
      () => writeFileSync("complete", "ok"),
      (error) => writeFileSync("complete", error.stack),
    ),
  );
}

async function run(ctx) {
  const sessions = new Map();
  const requests = new Map();
  const controllers = new Map();
  const pair = Promise.withResolvers();
  let waiting = 0;
  const clientApp = client({ name }).onNotification(methods.client.session.update, () => {});
  const configFile = resolve("aw.json");
  const cli = (...argv) => promisify(execFile)(process.env.AW_TEST_BINARY, argv, { timeout: 15000 });
  const bridge = await createDeepSeekBridge({
    configFile,
    descriptorFile: resolve("descriptor.json"),
    acpClient: mode === "acp" ? clientApp : undefined,
    async onApprovalRequested(request, signal) {
      const id = sessions.get(request.sessionId);
      requests.get(id).push(request);
      record("prompts.jsonl", { id, request });
      if (request.event === "tool.before") {
        if (id === "allow" || id === "reject") {
          if (++waiting === 2) pair.resolve();
          await pair.promise;
        }
        return id === "before-reject" ? "reject_once" : "allow_once";
      }
      if (id === "cwd-change") {
        mkdirSync("changed");
        await ctx.workingDirectory.set(ctx.agents.get(request.sessionId), resolve("changed"), signal);
      }
      if (id === "reject") return "reject_once";
      if (id === "cancel") return "cancelled";
      if (["timeout", "abort", "disconnect"].includes(id)) {
        const start = performance.now();
        if (id === "abort") controllers.get(id).abort();
        if (id === "disconnect") connection.close();
        if (!signal.aborted)
          await new Promise((done) => signal.addEventListener("abort", done, { once: true }));
        record("withdrawn.jsonl", { id, ms: performance.now() - start });
      }
      return "allow_once";
    },
  });
  const toAgent = new TransformStream(),
    toClient = new TransformStream();
  const connection = clientApp.connect(ndJsonStream(toAgent.writable, toClient.readable));
  try {
    await ctx.plugin({
      name: "approval-fixture-acp",
      inject: nativeAcp.inject,
      apply(scope) {
        nativeAcp.apply(scope, {
          provider: "deepseek-official",
          model: "deepseek-chat",
          stream: ndJsonStream(toClient.writable, toAgent.readable),
        });
      },
    });
    await ctx.plugin(bridge.plugin);
    await cli("connect", "--config", configFile, "--sdk-pid", String(process.pid), "--timeout-ms", "8000");
    await connection.agent.request(methods.agent.initialize, { protocolVersion: 1, clientCapabilities: {} });
    const status = JSON.parse((await cli("service", "status", "--config", configFile)).stdout);
    const [{ instance_id: owner }] = status.result.instances;

    async function runCase(id) {
      const cwd = process.cwd();
      const { sessionId } = await connection.agent.request(methods.agent.session.new, {
        cwd,
        mcpServers: [],
      });
      const controller = new AbortController();
      sessions.set(sessionId, id);
      controllers.set(id, controller);
      requests.set(id, []);
      try {
        await bridge.runTask(
          sessionId,
          () =>
            connection.agent.request(
              methods.agent.session.prompt,
              { sessionId, prompt: [{ type: "text", text: id }] },
              { cancellationSignal: controller.signal },
            ),
          { cwd, signal: connection.signal },
        );
      } catch (error) {
        if (!controller.signal.aborted && !connection.signal.aborted) throw error;
      }
      if (id !== "disconnect") await connection.agent.request(methods.agent.session.close, { sessionId });
      const prompts = requests.get(id);
      const expected = [];
      if (!["rounded", "duplicate-literal", "duplicate-escaped"].includes(id)) {
        if (events["tool.before"]) expected.push("tool.before");
        if (events["permission.request"] && !["native-deny", "before-reject", "policy-only"].includes(id))
          expected.push("permission.request");
      }
      assert.deepEqual(
        prompts.map((row) => row.event),
        expected,
        id,
      );
      for (const request of prompts) {
        assert.equal(request.sessionId, sessionId);
        assert.deepEqual(request.toolCall, {
          cwd,
          name: "bash",
          nativeName: "bash",
          rawInputJson: args(id),
          toolCallId: "same-call",
        });
        assert.equal(
          request.reason,
          request.event === "tool.before" ? "Review this call" : "Native Bash confirmation",
        );
        // Replaying a real delivered request as its original owner after completion must fail.
        await assert.rejects(
          rpc(
            resolve("state/aw.sock"),
            status.identity,
            {
              method: "approval_reply",
              instance_id: owner,
              response: { version: request.version, requestId: request.requestId, decision: "allow_once" },
            },
            2000,
          ),
          (error) => ["approval_unknown", "approval_closed"].includes(error.code),
        );
      }
      const marker = `marker-${id}`;
      if (id === "dispatch-change") {
        assert(existsSync("dispatch"));
        assert(!existsSync(resolve("dispatch", marker)));
      }
      const writes = existsSync(marker) ? readFileSync(marker, "utf8") : "";
      assert.equal(writes, ["allow", "policy-only", "observer-failure"].includes(id) ? "x" : "", id);
      record("passed.jsonl", {
        case: process.env.AW_DSH_LABEL + "-" + id, presenterCalls: prompts.length,
        executions: writes.length, passed: true,
      });
    }
    await Promise.all(cases.slice(0, 2).map(runCase));
    for (const id of cases.slice(2)) await runCase(id);
  } finally {
    connection.close();
    await bridge.close();
  }
}
