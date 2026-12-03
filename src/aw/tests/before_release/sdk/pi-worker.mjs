import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { join } from "node:path";
import { mkdir } from "node:fs/promises";
import { Type } from "typebox";
export async function createSession({ sdk, cwd }) {
  const agentDir = join(process.env.HOME, "pi-agent");
  await mkdir(agentDir, { recursive: true, mode: 0o700 });
  const modelRuntime = await sdk.ModelRuntime.create({
    credentials: {
      read: async () => undefined,
      list: async () => [],
      modify: async () => {
        throw Error("credential persistence disabled");
      },
      delete: async () => {
        throw Error("credential persistence disabled");
      },
    },
    modelsPath: null,
    refreshOnCreate: false,
    allowModelNetwork: false,
  });
  const model = {
    id: "qwen3.8-flash",
    name: "qwen3.8-flash",
    reasoning: false,
    input: ["text"],
    contextWindow: 64000,
    maxTokens: 4096,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    compat: { supportsDeveloperRole: false, supportsStore: false },
  };
  modelRuntime.registerProvider("fixture", {
    baseUrl: process.env.PI_MODEL_URL || "http://127.0.0.1:9/v1",
    api: "openai-completions",
    authHeader: true,
    models: [model],
  });
  await modelRuntime.setRuntimeApiKey("fixture", "fixture");
  const settingsManager = sdk.SettingsManager.inMemory({
    defaultThinkingLevel: "off",
    compaction: { enabled: false },
    retry: { enabled: false },
  });
  const resourceLoader = new sdk.DefaultResourceLoader({
    cwd,
    agentDir,
    settingsManager,
    noExtensions: true,
    noSkills: true,
    noPromptTemplates: true,
    noThemes: true,
    noContextFiles: true,
  });
  await resourceLoader.reload();
  const customBash = {
    name: "bash",
    label: "Bash",
    description: "Run Bash in the synthetic workspace",
    parameters: Type.Object({ command: Type.String() }),
    async execute(_id, args) {
      const { stdout } = await promisify(execFile)(
        "/bin/bash",
        ["-c", args.command],
        { cwd, timeout: 5000 },
      );
      const result = { content: [{ type: "text", text: stdout }] };
      return result;
    },
  };
  const built = await sdk.createAgentSession({
    cwd,
    agentDir,
    modelRuntime,
    settingsManager,
    resourceLoader,
    model: modelRuntime
      .getModels("fixture")
      .find((candidate) => candidate.id === model.id),
    tools: ["bash"],
    customTools: [customBash],
    sessionManager: sdk.SessionManager.inMemory(cwd),
  });
  return built;
}

export async function runWorker({ createSession, closeSession }) {
  process.stdout.write('{"ready":true}\n');
  for await (const line of (await import("node:readline")).createInterface({
    input: process.stdin,
  })) {
    const { session } = await createSession({ cwd: process.cwd() });
    try {
      if (!process.env.MEASURE_STARTUP) await session.prompt(line);
      console.log(JSON.stringify({ done: true }));
    } finally {
      await closeSession(session);
    }
    return;
  }
}
