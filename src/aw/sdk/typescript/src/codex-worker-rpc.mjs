// Local stdio framing and the fresh-thread contract for Codex 0.166.0.
import { AwError } from "./transport.mjs";

export const frameLimit = 4 * 1024 * 1024;
export const record = value => value !== null && typeof value === "object" && !Array.isArray(value);
const only = (value, keys) => record(value) && Object.keys(value).every(key => keys.includes(key));

// JSON.parse exposes the original number token on Node 22+. Compare normalized
// decimal spellings so the callback sent to the Provider round-trips exactly.
function decimal(token) {
  const [mantissa, exponent = "0"] = token.toLowerCase().split("e");
  const [whole, fraction = ""] = mantissa.split(".");
  const unsigned = (whole + fraction).replace(/^-?0*/, "");
  if (!unsigned) return "0";
  let end = unsigned.length;
  while (unsigned[end - 1] === "0") end--;
  const digits = unsigned.slice(0, end);
  const trailing = unsigned.length - end;
  return [mantissa.startsWith("-"), digits, Number(exponent) - fraction.length + trailing].join("/");
}

const utf8 = new TextDecoder("utf-8", { fatal: true });

function parseExact(text) {
  return JSON.parse(text, (_key, value, context) => {
    if (typeof value === "number" && (!Number.isFinite(value) || Object.is(value, -0) ||
        (Number.isInteger(value) && !Number.isSafeInteger(value)) ||
        decimal(context.source) !== decimal(JSON.stringify(value))))
      throw Error("Unrepresentable Codex number");
    return value;
  });
}

export function decodeJSON(bytes) {
  return parseExact(utf8.decode(bytes));
}

export function decodeNativeFrame(line) {
  const text = utf8.decode(line);
  const frame = JSON.parse(text);
  if (!record(frame) || (Object.hasOwn(frame, "method") && typeof frame.method !== "string"))
    throw Error("Invalid native Codex frame");
  if (Object.hasOwn(frame, "id")) {
    if (typeof frame.id !== "string" && !Number.isSafeInteger(frame.id))
      throw Error("Invalid native Codex request ID");
    return parseExact(text);
  }
  if (!frame.method) throw Error("Missing native Codex notification method");
  // Notification params are opaque. Only the envelope and turn/completed's
  // threadId are inspected; the original line is sent to the client.
  return frame;
}

export async function* frameLines(stream) {
  let chunks = [], size = 0;
  for await (const chunk of stream) {
    const bytes = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    let start = 0;
    while (start < bytes.length) {
      const end = bytes.indexOf(10, start);
      const part = bytes.subarray(start, end < 0 ? undefined : end);
      size += part.length;
      if (size > frameLimit) throw Error("Codex frame exceeds limit");
      if (end < 0) {
        chunks.push(part);
        break;
      }
      chunks.push(bytes.subarray(start, end + 1));
      const line = Buffer.concat(chunks, size + 1);
      chunks = [];
      size = 0;
      yield line;
      start = end + 1;
    }
  }
  if (size) throw Error("Incomplete Codex frame");
}

export async function* frames(stream) {
  for await (const line of frameLines(stream)) {
    const frame = decodeJSON(line);
    if (!record(frame)) throw Error("Invalid Codex frame");
    yield frame;
  }
}

export function writeLine(stream, line) {
  return new Promise((resolve, reject) => stream.write(line, error => error ? reject(error) : resolve()));
}

export function writeFrame(stream, frame) {
  const line = JSON.stringify(frame);
  if (Buffer.byteLength(line) > frameLimit) throw Error("Codex frame exceeds limit");
  return writeLine(stream, line + "\n");
}

export function allowed(frame, cwd, provider, known, interactive = false) {
  if (!only(frame, ["id", "method", "params", "jsonrpc"])) return false;
  const p = Object.hasOwn(frame, "params") ? frame.params : {};
  if (!record(p)) return false;
  switch (frame.method) {
    case "initialized":
      return !Object.hasOwn(frame, "id") && only(p, []);
    case "initialize":
      return only(p, ["clientInfo", "capabilities"])
        && typeof p.clientInfo?.name === "string" && /^[a-zA-Z0-9_.-]+$/.test(p.clientInfo.name)
        && (p.capabilities === undefined || record(p.capabilities))
        && !(Array.isArray(p.capabilities?.optOutNotificationMethods) &&
          p.capabilities.optOutNotificationMethods.some(method => method === "turn/completed" || (interactive && method === "turn/started")));
    case "thread/start": {
      const config = Object.hasOwn(p, "config") ? p.config : {};
      return only(p, ["cwd", "model", "modelProvider", "ephemeral", "config", "developerInstructions"])
        && (p.cwd === undefined || p.cwd === cwd)
        && (p.modelProvider === undefined || p.modelProvider === provider)
        && only(config, ["model_context_window", "model_reasoning_effort"])
        && (config.model_context_window === undefined ||
          (Number.isSafeInteger(config.model_context_window) && config.model_context_window > 0))
        && (config.model_reasoning_effort === undefined ||
          ["minimal", "low", "medium", "high", "xhigh"].includes(config.model_reasoning_effort));
    }
    case "turn/start":
      return only(p, ["threadId", "input"]) && known.has(p.threadId) && Array.isArray(p.input)
        && p.input.every(item => only(item, ["type", "text", "text_elements"]) && item.type === "text"
          && typeof item.text === "string" && (item.text_elements === undefined ||
            (Array.isArray(item.text_elements) && item.text_elements.length === 0)));
    case "turn/interrupt":
      return only(p, ["threadId", "turnId"]) && known.has(p.threadId) && typeof p.turnId === "string";
    default:
      return false;
  }
}

const names = {
  "session.start": "sessionStart", "turn.stop": "stop", "input.submit": "userPromptSubmit",
  "tool.before": "preToolUse", "tool.after": "postToolUse",
};

export function protectsResults(routes) {
  const after = routes.events["tool.after"];
  return !!after && (Object.values(after.steps ?? {}).includes("withhold_result") ||
    routes.hooks?.some(hook => hook.event === "tool.after" && hook.protects_result === true) ||
    !!after.replacement_step && !routes.hooks?.some(hook => hook.event === "tool.after" &&
      hook.step === after.replacement_step && hook.assurance === "best_effort"));
}

export function directCatalog(catalog) {
  return Array.isArray(catalog?.models) && catalog.models.length > 0 &&
    catalog.models.every(model => record(model) && (model.tool_mode == null || model.tool_mode === "direct"));
}

export function verifyInventory(routes, inventory, settings, cwd, provider, aw, direct, interactive = false) {
  const rows = inventory?.data;
  const config = settings?.config;
  if (rows?.length !== 1 || rows[0].cwd !== cwd || !Array.isArray(rows[0].errors) ||
      rows[0].errors.length || !Array.isArray(rows[0].hooks) || config?.model_provider !== provider)
    throw new AwError("codex_worker_inventory_invalid");
  const shell = config.shell_environment_policy;
  if (shell?.inherit !== "none" || shell.experimental_use_profile === true ||
      Object.keys(shell.set ?? {}).some(key => key.toUpperCase().startsWith("AW_CODEX_")) || config.profile)
    throw new AwError("codex_worker_shell_environment_unverified");
  const features = config.features ?? {};
  if (!record(features) || ["code_mode", "code_mode_only", "hooks", "codex_hooks"].some(
    key => Object.hasOwn(features, key) && typeof features[key] !== "boolean"
  ) || (features.hooks ?? features.codex_hooks) === false) throw new AwError("codex_worker_features_invalid");

  for (const event of Object.keys(routes.events)) {
    if (interactive && event === "permission.request") continue;
    if (!Object.hasOwn(names, event)) throw new AwError("codex_worker_route_unsupported");
    const lifecycle = ["session.start", "turn.stop"].includes(event);
    const command = lifecycle
      ? `if [ -n "$AW_CODEX_LIFECYCLE" ]; then exec python3 -B "$AW_CODEX_LIFECYCLE" ${event}; fi`
      : `'${aw.replaceAll("'", "'\"'\"'")}' codex-hook --event ${event}`;
    const handlers = rows[0].hooks.filter(h => h.eventName === names[event]);
    const owned = handlers.filter(h => h.handlerType === "command" && h.command === command);
    const [h] = owned;
    if (owned.length !== 1 || h.enabled !== true || h.async !== false || h.timeoutSec !== 60 ||
        h.matcher !== (["input.submit", "turn.stop"].includes(event) ? null : ".*") ||
        !["trusted", "managed"].includes(h.trustStatus)) throw new AwError(`codex_worker_hook_invalid:${event}`);
    if (event === "tool.before" && (routes.require_final_input || interactive) && handlers.length !== 1)
      throw new AwError("codex_worker_peer_pre_tool");
    if (event === "tool.after" && (interactive || protectsResults(routes)) &&
        (!direct || features.code_mode || features.code_mode_only || handlers.length !== 1))
      throw new AwError("codex_worker_result_gate_unavailable");
  }
}

export async function verifyLiveInventory(query, routes, { cwd, provider, aw, catalogPath, interactive, guardOnly }, threadId, revision) {
  if (revision !== undefined && revision !== routes.policy_revision)
    throw Error("Codex thread requires fresh admission after policy change");
  const [hooks, settings] = await Promise.all([
    query("hooks/list", threadId ? { threadId } : { cwds: [cwd] }),
    query("config/read", { cwd, includeLayers: false }),
  ]);
  verifyInventory(routes, hooks, settings, cwd, provider, aw,
    catalogPath && settings.config.model_catalog_json === catalogPath, interactive);
  if (guardOnly && (!catalogPath || settings.config.model_catalog_json !== catalogPath))
    throw Error("Codex direct tool mode unverified");
  if (interactive || guardOnly || protectsResults(routes)) {
    const features = await query("experimentalFeature/list", { threadId, limit: 1000 });
    for (const name of ["code_mode", "code_mode_only"]) {
      if (features.nextCursor != null || features.data.find(f => f.name === name)?.enabled !== false)
        throw Error("Codex direct tool mode unverified");
    }
  }
}
