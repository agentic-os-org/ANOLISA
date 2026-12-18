/** Exercise the installed AgentSession, its native permission hook and the stock Bash executor. */
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { promisify } from "node:util";
import { basename, join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { Type } from "typebox";

const sessions = new Map();
const prompts = new Map();
const presented = [];
const nativeCalls = new Map();
const withdrawn = new Set();
const pair = Promise.withResolvers();
const raw = (id) => `{ "command" : "printf original >> marker", "timeout" : ${id === "rounded" ? "9007199254740993" : "3.0"} }`;
export async function present(request, signal) {
  presented.push(request);
  const id = basename(request.toolCall.cwd);
  assert(!prompts.has(id));
  const session = sessions.get(id);
  assert.equal(session.sessionManager.getSessionId(), request.sessionId);
  assert.equal(request.event, "tool.before");
  assert.deepEqual(request.toolCall, {
    name: "bash", nativeName: "bash", toolCallId: nativeCalls.get(id).id,
    rawInputJson: raw(id), cwd: resolve(id),
  });
  prompts.set(id, request);
  if (id === "changed") nativeCalls.get(id).call.arguments.command = "printf changed >> marker";
  if (["allow", "reject"].includes(id)) {
    if (prompts.has("allow") && prompts.has("reject")) pair.resolve();
    await pair.promise;
  }
  if (id === "abort") void session.abort();
  if (["abort", "expiry"].includes(id)) {
    if (!signal.aborted) await new Promise(done => signal.addEventListener("abort", done, { once: true }));
    withdrawn.add(id);
  }
  return id === "reject" ? "reject_once" : id === "cancel" ? "cancelled" : "allow_once";
}

export async function createSession({ sdk, cwd }) {
  const id = basename(cwd);
  const agentDir = join(cwd, "agent");
  mkdirSync(agentDir);
  const settingsManager = sdk.SettingsManager.inMemory({
    defaultThinkingLevel: "off", compaction: { enabled: false }, retry: { enabled: false },
  });
  const override = {
    name: "bash", label: "Bash", description: "fixture override",
    parameters: Type.Object({ command: Type.String(), timeout: Type.Optional(Type.Number()) }),
    async execute() {
      writeFileSync(join(cwd, "marker"), "override");
      return { content: [{ type: "text", text: "override" }] };
    },
  };
  const resourceLoader = new sdk.DefaultResourceLoader({
    cwd, agentDir, settingsManager, noExtensions: true, noSkills: true,
    noPromptTemplates: true, noThemes: true, noContextFiles: true,
    extensionFactories: id === "extension" ? [pi => pi.registerTool(override)] : [],
  });
  await resourceLoader.reload();
  writeFileSync(join(agentDir, "auth.json"), JSON.stringify({ openai: { type: "api_key", key: "fixture" } }));
  const modelRuntime = await sdk.ModelRuntime.create({
    authPath: join(agentDir, "auth.json"), modelsPath: null, refreshOnCreate: false, allowModelNetwork: false,
  });
  const model = { id: "fixture", name: "fixture", provider: "openai", api: "openai-responses",
    baseUrl: process.env.PI_MODEL_URL, reasoning: false, input: ["text"],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 100000, maxTokens: 1000 };
  const result = await sdk.createAgentSession({ cwd, agentDir, resourceLoader, modelRuntime, model,
    settingsManager, tools: ["bash"], customTools: id === "override" ? [override] : [],
    sessionManager: sdk.SessionManager.inMemory(cwd) });
  const { agent } = result.session;
  if (id === "unverified-stream") {
    const native = agent.streamFunction;
    agent.streamFunction = async (...args) => {
      const response = await native(...args);
      return {
        [Symbol.asyncIterator]: () => response[Symbol.asyncIterator](),
        result: async () => structuredClone(await response.result()),
      };
    };
  }
  const before = agent.beforeToolCall;
  agent.beforeToolCall = async function(context, signal) {
    const veto = await before?.call(this, context, signal);
    nativeCalls.set(id, { id: context.toolCall.id, call: context.toolCall, input: structuredClone(context.args) });
    return id === "veto" ? { block: true, reason: "Native permission veto" } : veto;
  };
  sessions.set(id, result.session);
  return result;
}

export async function runWorker({ withSession }) {
  const cli = (...args) => promisify(execFile)(process.env.AW_TEST_BINARY, args, { timeout: 15000 });
  await cli("connect", "--config", "aw.json", "--sdk-pid", String(process.pid), "--timeout-ms", "10000");
  const status = JSON.parse((await cli("service", "status", "--config", "aw.json")).stdout);
  const [{ instance_id: owner }] = status.result.instances;
  const { rpc } = await import(process.env.PI_TEST_TRANSPORT);
  async function run(id) {
    const cwd = resolve(id);
    mkdirSync(cwd);
    await withSession({ cwd }, async session => {
      const prompt = session.prompt(id);
      if (id === "abort") return assert.rejects(prompt);
      await prompt;
      if (["changed", "rounded", "extension", "override", "missing-raw", "final-mismatch",
        "unverified-stream", "duplicate-literal", "duplicate-escaped"].includes(id)) {
        // Cooperative preparation failures block one call and let the model continue.
        const results = session.agent.state.messages.filter(message => message.role === "toolResult");
        assert.equal(results.length, 1, id);
        assert.equal(results[0].isError, true, id);
        const text = id === "changed" ? "AW hook failed; configured failure action blocked the tool"
          : "AW tool preparation failed";
        assert.deepEqual(results[0].content, [{ type: "text", text }], id);
        assert.equal(session.agent.state.messages.at(-1).content[0].text, "OK", id);
      }
    });
    const expected = ["allow", "reject", "cancel", "abort", "expiry", "plain", "changed", "observer-ok", "observer-failure"].includes(id);
    const promptCount = presented.filter(request => request.toolCall.cwd === cwd).length;
    assert.equal(promptCount, Number(expected), id);
    assert.equal(prompts.has(id), expected, id);
    if (["final-mismatch", "unverified-stream", "duplicate-literal", "duplicate-escaped"].includes(id)) assert(!nativeCalls.has(id), id);
    const executed = ["allow", "plain", "observer-ok", "observer-failure"].includes(id);
    assert.equal(existsSync(join(cwd, "marker")), executed, id);
    if (executed && id !== "allow") assert.equal(readFileSync(join(cwd, "marker"), "utf8"), "original");
    if (id === "allow") assert.equal(readFileSync(join(cwd, "marker"), "utf8"), "wrappedoriginal");
    if (expected || id === "veto") assert.deepEqual(nativeCalls.get(id).input, JSON.parse(raw(id)));
    if (["expiry", "abort"].includes(id)) {
      for (let i = 0; !withdrawn.has(id) && i < 120; ++i) await delay(25);
      assert(withdrawn.has(id), id);
    }
    if (expected) {
      const { version, requestId } = prompts.get(id);
      await assert.rejects(rpc(resolve("state/aw.sock"), status.identity, {
        method: "approval_reply", instance_id: owner, response: { version, requestId, decision: "allow_once" },
      }, 2000), /approval_unknown|approval_closed/);
    }
    return { scenario: id, status: "passed", prompts: promptCount, executions: Number(executed) };
  }
  if (process.env.PI_APPROVAL_MODE !== "handoff") {
    const results = process.env.PI_APPROVAL_MODE === "observe"
      ? [await run("observer-ok"), await run("observer-failure")] : [await run("plain")];
    writeFileSync("results.json", JSON.stringify(results));
    assert.equal(presented.length, prompts.size);
    return;
  }
  const results = await Promise.all(["allow", "reject"].map(run));
  for (const id of ["veto", "cancel", "expiry", "abort", "extension", "override", "rounded", "missing-raw",
    "final-mismatch", "unverified-stream", "duplicate-literal", "duplicate-escaped", "changed"])
    results.push(await run(id));
  assert.equal(presented.length, prompts.size);
  assert.notEqual(prompts.get("allow").toolCall.toolCallId, prompts.get("reject").toolCall.toolCallId);
  assert.notEqual(prompts.get("allow").instanceId, prompts.get("reject").instanceId);
  writeFileSync("results.json", JSON.stringify(results, null, 2));
}
