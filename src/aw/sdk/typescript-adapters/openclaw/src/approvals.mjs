/** Application-owned approval source for the pinned foreground Gateway. */
import { createHash } from "node:crypto";
import { readFileSync, realpathSync, statSync } from "node:fs";
import { dirname, isAbsolute, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { types } from "node:util";
import { Instance, AwError, checkNativeApprovalInput } from "../../../typescript/src/client.mjs";
import { loadConfiguration } from "../../../typescript/src/configuration.mjs";
import { installVerifiedPatch } from "../../../../crates/aw-adapter/native/shared/js-runtime/module-patch.mjs";

const profile = { adapter: "openclaw", version: "2026.9.6", entrypoint: "gateway-exec-approvals" };
const model = "@openclaw/ai/dist/openai-completions-stream-BpuJ0ZOA.mjs";
const exec = "openclaw/dist/bash-tools-B2oth0P7.mjs";
const runtime = "openclaw/dist/bash-tools.exec-runtime-DO1dSeBv.mjs";
const host = "openclaw/dist/host-S-RnY5QX.mjs";
const spawnUtils = "openclaw/dist/spawn-utils-BqNqLiIK.mjs";
const files = {
  [host]: "abdf6d06682f4e658b601d4bd636f4a3771af64980dcc4c23a25b0fdd6ab9b77",
  [spawnUtils]: "bbf0e2fc51e288c5274ba9d7f19e0a872f7ad5ee433f2c11cac4c96d0d62dec5",
  "openclaw/dist/supervisor-Dye57EtO.mjs": "330c799940b1db91a512bd6726f288cf9bdc4e3d60efa3fa5a65a7e5df1dd7fd",
  "openclaw/dist/child-WoujtRwa.mjs": "4b85e7ac2e0cda0d8a1a2990ce5424d530db78be2eb7ef7d605a22117bf8b085",
  [runtime]: "9d84be828ba5c7ea565b1b006e52cdcbf58d448d83b576ee0a33c3307868b7c7",
  "openclaw/openclaw.mjs": "4dd36d2ed0cb154456c4a09a951a2e8f2508a5dd6ff2fe0688d4e1c8f773fcb5",
  "openclaw/dist/agent-core-DG5aPUnb.mjs": "96221c65ea8e15d6499ca9f817e5d7629151b42c6d9742000791f2f48f2cebcd",
  "openclaw/dist/agent-tools.before-tool-call-D6M7yTR3.mjs": "d2d7ac072f05c1a816be4e50d9ad32f3205e1d312ae0a2a2fc029218dd67a171",
  "openclaw/dist/tool-execution-context-C6v2UVPI.mjs": "17e1286b50ee915fa28d5741614a48295994c978e4a64b77ea6b163f674a0082",
  "@openclaw/ai/dist/transports.mjs": "038e2c72e79a3e1c9d06e9c5f3a61a13acc297e1026696da24fee634a3bc4abc",
  [model]: "fa04ec26835dcc7afdf1ecb8e89a5d7299222b55cc15a778fcfacfd417123287",
  [exec]: "5c92ef9d8bea5db6a64d2a0b6fecf43c060886e3fddcc80d450472c69974d916",
};
function deny() { throw new AwError("openclaw_exec_approval_unverified"); }
const rawCalls = new WeakMap();
const approved = new WeakMap();
let owner;
let currentCall;
let pluginReady = false;
let spawnGuardReady = false;
let closed = false;

// Keep the provider's string on the actual in-memory call object. A replayed
// transcript or an independently constructed call with the same ID has no entry.
export function recordExecFragment(block, delta, native, api) {
  if (block.name !== "exec" || api !== "openai-completions") return;
  let record = rawCalls.get(block);
  if (!record) {
    record = { id: delta.id, raw: "", valid: Boolean(delta.id && delta.function?.name === "exec") };
    rawCalls.set(block, record);
  }
  if (record.sealed || !native || record.id !== block.id || delta.id && delta.id !== record.id ||
      delta.function?.name && delta.function.name !== "exec") record.valid = false;
  const part = delta.function?.arguments ?? "";
  if (typeof part !== "string" || record.raw.length + part.length > 1024 * 1024) record.valid = false;
  if (record.valid) record.raw += part;
}

export function sealExecInput(call) {
  const row = rawCalls.get(call);
  if (row) row.sealed = row.valid && row.raw === call.partialArgs && row.id === call.id;
}

function directory(state) {
  if (state?.host !== "gateway" || state.resolution?.kind !== "local") deny();
  return directoryIdentity(state.resolution.hostCwd);
}
function directoryIdentity(path) {
  if (typeof path !== "string" || !isAbsolute(path) || realpathSync(path) !== path) deny();
  const stat = statSync(path, { bigint: true });
  if (!stat.isDirectory()) deny();
  return { path, dev: stat.dev, ino: stat.ino };
}
function sameDirectory(a, b) {
  if (a.path !== b.path || a.dev !== b.dev || a.ino !== b.ino) deny();
}
function validateIdentity(value) {
  if (typeof value !== "string" || !value.trim() || Buffer.byteLength(value) > 512) deny();
  return value;
}
function checkCall(call, id, raw, args) {
  if (!call || call.id !== id || call.name !== "exec" || !args || typeof args !== "object") deny();
  // Only the foreground scalar exec dialect has been bound to this executor.
  if (types.isProxy(args) || ![Object.prototype, null].includes(Object.getPrototypeOf(args))) deny();
  const fields = { command: "string", workdir: "string", timeoutSeconds: "number" };
  if (!Object.hasOwn(args, "command")) deny();
  for (const key of Reflect.ownKeys(args)) {
    const prop = Object.getOwnPropertyDescriptor(args, key);
    if (!Object.hasOwn(fields, key) || !prop.enumerable || !Object.hasOwn(prop, "value") ||
        typeof prop.value !== fields[key]) deny();
  }
  checkNativeApprovalInput(raw, args);
}
const narrow = selectors => Array.isArray(selectors) && selectors.length > 0 &&
  selectors.every(s => s === "exec" || s === "native:openclaw:exec");
function validRoutes(routes) {
  return routes.hooks.length > 0 && Boolean(routes.events["tool.before"]?.approval_timeout_ms) &&
    routes.hooks.every(h => h.event === "tool.before" && h.on_error === "block" &&
      (narrow(h.event_tools) || narrow(h.step_tools)));
}

export async function prepareExecApproval(call, args, context, state) {
  const record = rawCalls.get(call);
  rawCalls.delete(call);
  if (closed || !pluginReady || !spawnGuardReady || !owner || !record?.sealed || !record.valid || !(context.signal instanceof AbortSignal)) deny();
  const session = validateIdentity(context.hookContext?.sessionId);
  const run = validateIdentity(context.hookContext?.runId);
  const id = validateIdentity(context.toolCallId);
  if (id !== record.id) deny();
  checkCall(call, id, record.raw, args);
  const cwd = directory(state);
  const signal = context.signal;
  signal.throwIfAborted();
  const payload = { hook: "aw_exec_approval", session_id: session, run_id: run, call_id: id,
    name: "exec", input: structuredClone(args), raw_input_json: record.raw, cwd: cwd.path };
  const task = await owner.task({ cwd: cwd.path, signal });
  try {
    if (task.fallback || !validRoutes(task.routes)) deny();
    for (const hook of task.routes.hooks) {
      const reply = await task.invoke(hook, payload, signal);
      if (reply.code !== 0) deny();
      if (reply.stdout.length) {
        const response = JSON.parse(reply.stdout);
        if (!response || typeof response !== "object" || Array.isArray(response) || Object.keys(response).length) deny();
      }
    }
  } finally {
    await task.close();
  }
  signal.throwIfAborted();
  checkCall(call, id, record.raw, args);
  sameDirectory(cwd, directory(state));
  approved.set(call, { id, raw: record.raw, cwd, session, run, signal });
}

export function consumeExecApproval(call, args, id, context, state) {
  const ticket = approved.get(call);
  approved.delete(call);
  if (closed || !ticket?.seen || ticket.signal.aborted || ticket.id !== id ||
      context?.sessionId !== ticket.session || context?.runId !== ticket.run) deny();
  checkCall(call, id, ticket.raw, args);
  sameDirectory(ticket.cwd, directory(state));
  Object.freeze(args);
  const { cwd, signal } = ticket;
  return path => {
    if (closed || signal.aborted) deny();
    sameDirectory(cwd, directoryIdentity(path));
    return { awExecDirectory: { path, dev: String(cwd.dev), ino: String(cwd.ino) } };
  };
}

function registerPublicHooks(api) {
  if (api.id !== "aw-native-hooks" || !owner) deny();
  api.on("gateway_start", async () => {
    pluginReady = true;
    try {
      if (!await owner.connect()) deny();
    } catch (error) {
      pluginReady = false;
      throw error;
    }
  });
  api.on("gateway_stop", async () => { pluginReady = false; closed = true; await owner.close(); });
  api.on("before_tool_call", (event, ctx) => {
    if (event.toolName !== "exec") return;
    try {
      const call = currentCall()?.toolCall;
      const ticket = approved.get(call);
      if (!ticket || ticket.session !== ctx.sessionId || ticket.run !== ctx.runId ||
          ticket.id !== event.toolCallId || ticket.signal.aborted) deny();
      checkCall(call, ticket.id, ticket.raw, event.params);
      ticket.seen = true;
    } catch {
      return { block: true, blockReason: "AW exec approval does not cover this call" };
    }
  });
}

function verifyInstall(entry) {
  if (process.env.OPENCLAW_NO_RESPAWN !== "1" || process.env.NODE_DISABLE_COMPILE_CACHE !== "1") deny();
  if (process.argv[2] !== "gateway" || process.argv[3] !== "run" || !entry.endsWith("/node_modules/openclaw/openclaw.mjs")) deny();
  const modules = dirname(dirname(entry));
  for (const [name, expected] of Object.entries(files)) {
    const path = join(modules, name);
    if (realpathSync(path) !== path || createHash("sha256").update(readFileSync(path)).digest("hex") !== expected) deny();
  }
  for (const pkg of ["openclaw", "@openclaw/ai"]) {
    if (JSON.parse(readFileSync(join(modules, pkg, "package.json"))).version !== profile.version) deny();
  }
  return modules;
}

/** Install before importing the Gateway entry point. The owner supplies its UI callback. */
export async function installOpenClawExecApprovals(options) {
  if (owner || closed || typeof options.onApprovalRequested !== "function") deny();
  const modules = verifyInstall(realpathSync(process.argv[1]));
  const configured = await loadConfiguration({ ...options, profile, requiresService: true });
  ({ t: currentCall } = await import(pathToFileURL(join(modules, "openclaw/dist/tool-execution-context-C6v2UVPI.mjs"))));
  function guardModule(name, hooks, edits) {
    const first = readFileSync(join(modules, name), "utf8").split("\n", 1)[0];
    const header = "import { " + hooks.join(", ") + " } from " + JSON.stringify(import.meta.url) + ";\n";
    installVerifiedPatch({ target: "/node_modules/" + name, digest: files[name],
      patches: [
        { anchor: first, replacement: header + first },
        ...edits.map(([anchor, guard]) => ({ anchor, replacement: guard + "\n" + anchor })),
      ],
      onPatched({ url }) {
        if (fileURLToPath(url) !== join(modules, name)) deny();
      },
    });
  }
  guardModule(model, ["recordExecFragment", "sealExecInput"], [
    ["delete block.partialArgs;", "sealExecInput(block);"],
    ["const toolArgumentsDelta = toolCall.function?.arguments;",
      "recordExecFragment(block, toolCall, normalizedDelta.toolCalls === rawChoiceDelta.tool_calls, model.api);"],
  ]);
  guardModule(exec, ["prepareExecApproval", "consumeExecApproval"], [
    ["const hookContext = context.hookContext;",
      "await prepareExecApproval(getAgentToolExecutionContext()?.toolCall, execParams, context, getResolvedExecWorkdirPreparedState(execParams));"],
    ["const assertSourceActive = captureAgentToolSourceExecutionGuard(signal);",
      "const awCheckDirectory = consumeExecApproval(getAgentToolExecutionContext()?.toolCall, args, toolCallId, requestPreparation.getExecHookContext(args), requestPreparation.getResolvedExecWorkdirPreparedState(args));"],
    ["pty: params.pty === true && !sandbox,", "awCheckDirectory,"],
    ["execCommand: approvalDecision.execCommandOverride,", "awCheckDirectory: params.awCheckDirectory,"],
    ["execCommand: execCommandOverride,", "awCheckDirectory,"],
  ]);
  const spawnModule = new URL("./spawn.mjs", import.meta.url).href;
  // A service-child relay launches a second child in another process. It has no
  // directory-binding handoff, so only the ordinary shell launcher is admitted.
  const relay = "function prepareServiceChildRelay(params) {";
  const child = "openclaw/dist/child-WoujtRwa.mjs";
  installVerifiedPatch({ target: "/node_modules/" + child, digest: files[child], anchor: relay,
    replacement: relay + '\nif (params.cwd?.awExecDirectory) throw Error("OpenClaw approval requires a direct shell launcher");',
  });
  const brokerArgv = "resolveRuntimeWorkerArgv(spawnBrokerWorkerUrl)";
  installVerifiedPatch({ target: "/node_modules/" + host, digest: files[host],
    anchor: brokerArgv, replacement: `["--import", ${JSON.stringify(spawnModule)}, ...${brokerArgv}]`,
  });
  const direct = ": spawn(command, args, options);";
  const first = readFileSync(join(modules, spawnUtils), "utf8").split("\n", 1)[0];
  installVerifiedPatch({ target: "/node_modules/" + spawnUtils, digest: files[spawnUtils],
    patches: [
      { anchor: first, replacement: `import { launchExec } from ${JSON.stringify(spawnModule)};\n${first}` },
      { anchor: direct, replacement: ": launchExec(command, args, options);" },
    ],
  });
  // Carry the attested identity in the native cwd slot. A launcher without the
  // pinned guard cannot interpret this object as a pathname.
  installVerifiedPatch({
    target: "/node_modules/" + runtime, digest: files[runtime],
    onPatched({ url }) {
      if (fileURLToPath(url) !== join(modules, runtime)) deny();
      spawnGuardReady = true;
    },
    anchor: "beforeSpawn: assertHostPolicyCurrent",
    replacement: `cwd: opts.awCheckDirectory(input.cwd), beforeSpawn: () => {
      assertHostPolicyCurrent?.();
      opts.awCheckDirectory(input.cwd);
    }`,
  });
  owner = new Instance({ ...configured, capabilities: { ...profile, events: { "tool.before": ["observe", "block", "ask"] }, post_permission: false },
    install: routes => pluginReady && validRoutes(routes), onApprovalRequested: options.onApprovalRequested });
  Object.defineProperty(globalThis, Symbol.for("aw.openclaw.registerExecApprovalHooks"), { value: registerPublicHooks });
  return { async close() { closed = true; await owner.close(); } };
}
