/** Exercise the real public Pi Chat Completions sender after payload callbacks. */
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { existsSync, mkdtempSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { stream, streamSimple } from "@earendil-works/pi-ai/api/openai-completions";

export const awModelStream = process.env.ACTION === "report" ? stream : streamSimple;

export async function createSession({ sdk, cwd, name }) {
  const agentDir = mkdtempSync(join(cwd, "agent-"));
  const settingsManager = sdk.SettingsManager.inMemory({
    defaultThinkingLevel: "off", compaction: { enabled: false }, retry: { enabled: false },
  });
  const resourceLoader = new sdk.DefaultResourceLoader({
    cwd, agentDir, settingsManager, noExtensions: true, noSkills: true,
    noPromptTemplates: true, noThemes: true, noContextFiles: true,
  });
  await resourceLoader.reload();
  const authPath = join(agentDir, "auth.json");
  writeFileSync(authPath, JSON.stringify({ openai: { type: "api_key", key: "fixture" } }));
  const modelRuntime = await sdk.ModelRuntime.create({
    authPath, modelsPath: null, refreshOnCreate: false, allowModelNetwork: false,
  });
  const model = {
    id: "initial", name: "initial", provider: "openai", api: "openai-completions",
    baseUrl: process.env.PI_MODEL_URL, reasoning: false, input: ["text"],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow: 100000, maxTokens: 1000,
  };
  const result = await sdk.createAgentSession({
    cwd, agentDir, settingsManager, modelRuntime, resourceLoader, model,
    tools: [], sessionManager: sdk.SessionManager.inMemory(cwd),
  });
  const { agent } = result.session;
  // Pi's low-level Agent omits maxRetries. Exercise one real provider retry.
  const loopConfig = agent.createLoopConfig.bind(agent);
  agent.createLoopConfig = options => ({ ...loopConfig(options), maxRetries: 1 });
  agent.getApiKey = () => "fixture";
  agent.streamFunction = name === "custom" ? () => assert.fail("unverified sender") : awModelStream;
  agent.onPayload = () => ({
    model: name, messages: [{ role: "user", content: "测试" }], stream: true,
  });
  return result;
}

export async function runWorker({ args, createSession, withSession }) {
  if (args.length) {
    const [aw, config] = args;
    await withSession({ name: "offline" }, session =>
      assert.rejects(session.prompt("check"), /AW Pi model policy unavailable/));
    await promisify(execFile)(aw, [
      "connect", "--config", config, "--sdk-pid", String(process.pid), "--timeout-ms", "10000",
    ], { timeout: 15000 });
  }
  await assert.rejects(createSession({ name: "custom" }), /verified awModelStream/);
  const prompt = name => withSession({ name }, async session => {
    const pending = session.prompt("check");
    if (name === "cancelled") {
      for (let n = 0; n < 300 && !existsSync("checking"); ++n) await sleep(20);
      assert(existsSync("checking"));
      await session.abort();
      await pending.catch(() => {});
      return;
    }
    await pending;
    const reply = session.agent.state.messages.at(-1);
    const denied = name === "denied" || (name === "fault" && process.env.ACTION === "block");
    assert.equal(reply.stopReason, denied ? "error" : "stop", JSON.stringify(reply));
    if (denied) assert.match(reply.errorMessage, /Blocked by AW policy/);
  });
  await Promise.all([prompt("same"), prompt("same")]);
  for (const name of ["retry", "denied", "fault", "cancelled"]) await prompt(name);
}
