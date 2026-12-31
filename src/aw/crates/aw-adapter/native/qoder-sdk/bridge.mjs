/** Register AW on each Query before initialization; the caller owns its daemon and queries. */
import { diagnostics } from "./transport.mjs";
import { readFileSync, writeFileSync, renameSync, unlinkSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { isDeepStrictEqual } from "node:util";
import { resolveSkill, bindSkillQuery, noteSkillRead } from "./skills.mjs";
import { enforcesTool } from "./tool-hooks.mjs";
import { invoke, callbackTimeoutMs, verifyHookEnvironment } from "./callback.mjs";
import { randomUUID } from "node:crypto";
import { Reload } from "./reload.mjs";
import { Resident, bounded, validateHooks } from "./resident.mjs";
import { managedDaemon, daemonOwner, credentialOptions } from "./daemon.mjs";
import { managedMcpServer } from "./mcp.mjs";
import { Scope } from "./scope.mjs";
import { finalLaunch, queryFinal } from "./final-launch.mjs";
import { prewarm } from "./startup.mjs";
import { nativeConfiguration } from "./native-configuration.mjs";
import { pluginsAdmitted, runtimeOptions, sdkEntry, verifyNativeSettings } from "./native-options.mjs";
export { PRIVATE_EXECUTION_VERSION, executionEnvironment, hookEnvironment } from "./private.mjs";
export { NATIVE_COMMAND_WRAPPER_VERSION } from "./command-wrapper.mjs";

/** Initialize an admitted one-shot Query without submitting a prompt. */
export function startup(input) { return prewarm(createQuery, input); }

const deny = (reason) => ({ hookSpecificOutput: { hookEventName: "PreToolUse",
  permissionDecision: "deny", permissionDecisionReason: reason } });
const copy = (value) => JSON.parse(JSON.stringify(value));

function configuration() {
  const config = JSON.parse(readFileSync(process.env.AW_QODER_SDK_CONFIG, "utf8"));
  for (const key of ["sdk", "executable", "binding", "cwd", "ready_path", "ready_token"])
    if (typeof config[key] !== "string" || !config[key]) throw new Error(`Missing AW ${key}`);
  validateHooks(config);
  return config;
}

function runtime(config, options, operation) {
  runtimeOptions(config, options, operation);
  verifyHookEnvironment(options.env);
}

/** Start the SDK daemon after admission; the caller still owns stop(). */
export async function startDaemon(options) {
  const config = configuration();
  const { awSite = config.default_site ?? "global", ...nativeOptions } = options;
  const entry = sdkEntry(config, awSite);
  const environment = { ...process.env, ...(options.env ?? {}) };
  options = nativeOptions;
  options = { ...options, env: { ...environment },
    ...(options.auth ? { auth: credentialOptions(options.auth) } : {}) };
  runtime(config, { ...options, awSite }, "daemon");
  const sdk = await import(pathToFileURL(entry).href);
  const daemon = await managedDaemon(sdk, options, { ...config, sdk: entry, sdk_site: awSite }, bounded, environment);
  if (config.resident_policy_reload) {
    try {
      await new Scope(config, "qoder-sdk").ready();
      ready(config);
    } catch (error) {
      try { await daemon.stop(); }
      catch (cleanup) { throw new AggregateError([error, cleanup], "AW daemon startup cleanup failed"); }
      throw error;
    }
  }
  return daemon;
}

/** Preserve SDK tool definitions while requiring one managed MCP server per Query. */
export async function createSdkMcpServer(options) {
  return createServer(options);
}

/** The optional Qoder adapter supplies a client bound to this server name. */
export async function createRemoteMcpServer(options, callTool) {
  if (typeof callTool !== "function") throw new Error("Remote MCP requires callTool");
  return createServer(options, callTool);
}

async function createServer(options, callTool) {
  const config = configuration();
  if (!config.resident) throw new Error("Managed MCP requires an AW resident Query");
  const { awSite, ...nativeOptions } = options;
  const sdk = await import(pathToFileURL(sdkEntry(config, awSite)).href);
  return managedMcpServer(sdk, nativeOptions, callTool);
}

function compose(config, options) {
  const native = nativeConfiguration(config);
  const final = queryFinal(config);
  const finalEnforcing = final?.enforcing;
  config.skillState ??= {};
  if (options.transport != null || (!native && (!Array.isArray(options.settingSources) || options.settingSources.length ||
      options.settings != null || !pluginsAdmitted(options.plugins) ||
      Object.keys(options.extraArgs ?? {}).length ||
      options.permissionPromptToolName != null ||
      options.hooks?.PermissionRequest?.length)))
    throw new Error("AW Qoder SDK requires settingSources=[] and no settings, plugins, runtime or permission-hook overrides");
  runtime(config, options);
  daemonOwner(options.daemon, config);
  if (!config.resident && resolve(options.cwd ?? process.cwd()) !== config.cwd)
    throw new Error("Qoder Query cwd differs from the AW binding");
  const aliases = {Bash: "bash", Read: "file_read", Write: "file_write", Edit: "file_write"};
  const checked = name => !native && config.hooks.some(hook =>
    hook.event === "tool.before" && hook.assurance !== "best_effort" &&
    enforcesTool(hook, name, "qoder-sdk", aliases[name] ?? name));
  const hooks = Object.fromEntries(Object.entries(options.hooks ?? {}).map(([event, groups]) =>
    [event, groups.map((group) => ({ ...group, hooks: group.hooks.map((callback) =>
      async (payload, id, context) => {
        if (finalEnforcing) await final.wait(event, id);
        const guarded = event === "PreToolUse" && checked(payload.tool_name);
        const result = await callback(guarded || finalEnforcing ? copy(payload) : payload, id, context);
        if (finalEnforcing && (result?.systemMessage || result?.hookSpecificOutput?.additionalContext))
          throw new Error("AW Qoder final gate does not cover Hook context injection");
        if (guarded && result?.hookSpecificOutput?.updatedInput !== undefined)
          return deny("Tool argument rewriting is unsupported with AW");
        return result;
      }) }))]));
  for (const [event, nativeEvents] of [
    ["compact.before", ["PreCompact"]],
    ["session.start", ["SessionStart"]],
    ["session.end", ["SessionEnd"]],
    ["input.submit", ["UserPromptSubmit"]],
    ["tool.before", ["PreToolUse"]], ["tool.after", ["PostToolUse", "PostToolUseFailure"]],
  ]) {
    const sessionEvent = event === "compact.before" || event === "session.start" || event === "session.end";
    if (final && (event === "input.submit" || sessionEvent)) continue;
    const routes = config.hooks.filter((hook) => hook.event === event);
    if (!routes.length && !(native && event === "tool.before") && !finalEnforcing &&
        !(final && event === "tool.after")) continue;
    const body = async (input, id, { signal }) => {
      const payload = event === "compact.before" ? {
        hook_event_name: input.hook_event_name, session_id: input.session_id, cwd: input.cwd,
        compaction: { id: randomUUID(), trigger: input.trigger === "manual" ? "manual"
          : input.trigger === "auto" ? "automatic" : "unknown" },
      } : copy(input);
      if (event === "session.start" && payload.source === "compact") return {};
      if (final && !final.record(payload) && finalEnforcing) return deny("AW final gate does not cover this tool path");
      noteSkillRead(payload, config.skillState.query);
      if (event === "input.submit") payload.aw_turn_id = randomUUID();
      const verifySkill = routes.some(hook => hook.skill_check === true) ?
        await resolveSkill(payload, { ...options, env: config.skillEnvironment ?? options.env }, config.skillState.query, signal) : undefined;
      if (!sessionEvent && event !== "input.submit" && id !== undefined && id !== payload.tool_use_id)
        return event === "tool.before" ? deny("AW tool identity mismatch") : {};
      for (const hook of routes) {
        try {
          const result = await invoke(config, hook, payload, signal);
          if (result.hookSpecificOutput || result.decision === "block") return result;
          await verifySkill?.();
        } catch (error) {
          diagnostics.write(`AW ${event}/${hook.step} failed: ${error.message}; on_error=${hook.on_error}\n`);
          if (event === "input.submit" && (hook.on_error === "block" || signal?.aborted))
            return { decision: "block", reason: "AW input check failed; submission blocked" };
          if (event === "tool.before" && hook.on_error === "block")
            return deny("AW hook failed; configured failure action blocked the tool");
          if (config.resident && event === "tool.after" && hook.on_error === "block")
            throw error;
        }
      }
      return {};
    };
    const callback = finalEnforcing ? async (input, id, context) => {
      try { return await body(input, id, context); }
      finally { final.complete(input.hook_event_name, id); }
    } : body;
    for (const native of nativeEvents)
      (hooks[native] ??= []).push({ matcher: "*", hooks: [callback],
        timeout: routes.reduce((ms, hook) => ms + callbackTimeoutMs(hook), 1000) / 1000 });
  }
  const canUseTool = options.canUseTool && (async (name, input, context) => {
    const guarded = checked(name);
    const result = await options.canUseTool(name, guarded ? copy(input) : input, context);
    if (guarded && result?.updatedInput !== undefined && !isDeepStrictEqual(result.updatedInput, input))
      return { behavior: "deny", message: "Tool argument rewriting is unsupported with AW" };
    return result;
  });
  // The pinned Worker expands skill arguments before shell interpolation. Its
  // native switch must disable that secondary executor even for inert assets.
  const settings = !native && config.native_policy?.declarative_plugins ?
    { settings: { skills: { disableShellExecution: true } } } : {};
  return { ...options, ...settings, hooks, ...(canUseTool ? { canUseTool } : {}) };
}

function ready(config) {
  const temporary = `${config.ready_path}.${process.pid}.tmp`;
  try {
    writeFileSync(temporary, JSON.stringify({ version: 1, adapter: "qoder-sdk",
      pid: process.pid, token: config.ready_token, hooks: config.hooks.length }),
    { mode: 0o600, flag: "wx" });
    renameSync(temporary, config.ready_path);
  } finally {
    try { unlinkSync(temporary); } catch (error) { if (error.code !== "ENOENT") throw error; }
  }
}

/** Return the native Query after its initialization handshake accepts AW callbacks. */
export async function createQuery({ prompt, options }, initialization = {}) {
  let config = configuration();
  const final = finalLaunch(config, prompt, options);
  if (final) options = { ...options, tools: [...options.tools], settingSources: [],
    ...(options.allowedTools ? { allowedTools: [...options.allowedTools] } : {}),
    ...(options.env ? { env: { ...options.env } } : {}) };
  if (!nativeConfiguration(config) && config.native_policy?.declarative_plugins && !options.daemon)
    throw new Error("AW declarative profile requires a managed daemon");
  if (config.resident) {
    const resident = new Resident(config);
    return await resident.create(prompt, options, compose, ready, initialization);
  }
  if (options.awExecutionFactory !== undefined)
    throw new Error("Private execution requires an AW resident Query");
  if (options.awNativeExecutionFactory !== undefined)
    throw new Error("Native command execution requires an AW resident Query");
  const { awSite, ...nativeOptions } = options;
  const owner = daemonOwner(options.daemon, config);
  const site = awSite ?? owner?.site ?? config.default_site ?? "global";
  const entry = sdkEntry(config, site);
  if (owner && owner.sdk !== entry) throw new Error("AW Query site differs from its managed daemon");
  config = { ...config, sdk: entry, active_site: site };
  options = nativeOptions;
  const reload = config.reloadable ? new Reload(config) : undefined;
  config.skillEnvironment = owner?.environment ?? { ...process.env, ...(options.env ?? {}) };
  const composed = compose(config, options);
  const sdk = await import(pathToFileURL(config.sdk).href);
  let query;
  try {
    final?.prepare();
    query = sdk.query({ prompt: final ? final.input() : reload ? reload.input(prompt) : prompt,
      options: reload ? reload.decorate(composed) : composed });
    config.skillState.query = bindSkillQuery(query, config.hooks.some(hook => hook.skill_check === true));
    const result = await (initialization.initializeTimeoutMs === undefined ? query.initializationResult() :
      bounded(query.initializationResult(), initialization.initializeTimeoutMs));
    await verifyNativeSettings(config, query, bounded);
    const managed = reload ? await reload.attach(query, result) : query;
    final?.verify();
    ready(config);
    final?.release();
    return final ? Object.freeze({ [Symbol.asyncIterator]: () => managed[Symbol.asyncIterator](),
      close: () => { final.close(); return managed.close(); } }) : managed;
  } catch (error) {
    final?.cancel();
    initialization.discard?.();
    if (reload?.admitted) await reload.close();
    else {
      if (reload) { reload.closing = true; reload.initialized.resolve(); }
      await query?.return();
    }
    throw error;
  }
}
