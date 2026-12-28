/** Controller-side integration for a local Codex 0.166.0 Responses gateway. */
import { randomUUID } from "node:crypto";
import { isAbsolute, join } from "node:path";
import { SourceDenied } from "./sources.mjs";

const reviewedEvents = ["user_prompt_submit", "pre_tool_use", "post_tool_use"];

/**
 * Render pre-reviewed hashes for the first AW handler in each new private home.
 * Pass the canonical home path (via `realpath` when `CODEX_HOME` is reached
 * through a symlink), because Codex looks up trust keys by the physical
 * `hooks.json` path.
 */
export function reviewedHookTrust(home, pins) {
  if (!isAbsolute(home)) throw new Error("Codex home must be absolute");
  const lifecycle = ["session_start", "stop"].filter(event => Object.hasOwn(pins, event));
  return [...reviewedEvents, ...lifecycle].map(event => {
    const pin = pins[event];
    if (typeof pin !== "string" || !/^sha256:[a-f0-9]{64}$/.test(pin))
      throw new Error(`Missing reviewed Codex Hook hash for ${event}`);
    const key = JSON.stringify(`${join(home, "hooks.json")}:${event}:0:0`);
    return `\n[hooks.state.${key}]\ntrusted_hash = "${pin}"\n`;
  }).join("");
}

const reservedEnv = new Set([
  "HOME", "PATH", "SHELL", "USER", "LOGNAME", "PWD", "OLDPWD", "TMPDIR", "ENV",
  "IFS", "SHELLOPTS", "BASHOPTS", "LANG", "TERM", "SHLVL", "HTTP_PROXY",
  "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
]);
const reservedPrefix = /^(?:AW_|BASH_|CODEX_|DYLD_|GIT_|LC_|LD_|NODE_|PYTHON|SSH_|SSL_|XDG_)/;

/** Build the five native settings for the provider selected in the deployment. */
export function gatewayArgs(port, options) {
  if (!Number.isInteger(port) || port < 1 || port > 65535)
    throw new Error("Invalid Codex gateway port");
  const { provider, name, envKey } = options;
  if (typeof provider !== "string" || !/^[a-z][a-z0-9_-]{0,63}$/.test(provider))
    throw new Error("Invalid Codex gateway provider ID");
  if (typeof name !== "string" || !name.length || /[\p{Cc}\p{Cs}"']/u.test(name))
    throw new Error("Invalid Codex gateway provider name");
  if (typeof envKey !== "string" || !/^[A-Z][A-Z0-9_]{0,63}$/.test(envKey)
      || reservedEnv.has(envKey) || reservedPrefix.test(envKey))
    throw new Error("Invalid Codex gateway environment key");
  const prefix = `model_providers.${provider}`;
  return [
    `${prefix}.name=${JSON.stringify(name)}`,
    `${prefix}.base_url="http://127.0.0.1:${port}/v1"`,
    `${prefix}.env_key="${envKey}"`,
    `${prefix}.wire_api="responses"`,
    `${prefix}.supports_websockets=false`,
  ].flatMap(setting => ["-c", setting]);
}

const nonResults = new Set(["message", "reasoning", "function_call", "custom_tool_call"]);

// Codex normalizes MCP images to inline PNG, JPEG or WebP before model egress.
function isInlineImage(url) {
  if (typeof url !== "string") return false;
  const prefix = /^data:image\/(png|jpeg|webp);base64,/.exec(url);
  if (!prefix) return false;
  const data = url.slice(prefix[0].length);
  const bytes = Buffer.from(data, "base64");
  // Node's decoder also accepts whitespace, missing padding and non-base64 input.
  if (bytes.toString("base64") !== data) return false;
  switch (prefix[1]) {
    case "png": return bytes.subarray(0, 8).toString("hex") === "89504e470d0a1a0a";
    case "jpeg": return bytes.subarray(0, 3).toString("hex") === "ffd8ff";
    case "webp": return bytes.toString("latin1", 0, 4) === "RIFF"
      && bytes.toString("latin1", 8, 12) === "WEBP";
  }
}

/**
 * Forward only after checking all tool results. Each string result and each
 * input_text block counts as one scan. Inline images require explicit opt-in.
 * Protocol conversion and retries must consume the supplied payload.
 */
export function forwardCodexResponses(request, redactText, forward, { allowImageOutput = false } = {}) {
  if (!Array.isArray(request?.input) || request.previous_response_id != null
      || request.conversation != null || typeof redactText !== "function")
    throw new Error("Codex credential gate requires explicit Responses input");

  let scanned = 0;
  let changed = 0;
  function scrub(text) {
    let output;
    try {
      output = redactText(text);
    } catch {
      throw new Error("Codex credential scrubber unavailable");
    }
    if (typeof output !== "string") throw new Error("Invalid Codex credential scrubber reply");
    scanned++;
    if (output !== text) changed++;
    return output;
  }

  function checkPart(part) {
    if (part?.type === "input_text" && typeof part.text === "string"
        && Object.keys(part).every(key => ["type", "text"].includes(key)))
      return { type: part.type, text: scrub(part.text) };
    if (part?.type === "input_image" && allowImageOutput === true
        && Object.keys(part).every(key => ["type", "image_url", "detail"].includes(key))
        && (!Object.hasOwn(part, "detail") || ["auto", "low", "high", "original"].includes(part.detail))
        && isInlineImage(part.image_url))
      return { ...part };
    throw new Error("Unsupported Codex tool result at credential gate");
  }

  const input = Array.from(request.input, item => {
    if (nonResults.has(item?.type)) return item;
    if (!["function_call_output", "custom_tool_call_output"].includes(item?.type)
        || Object.keys(item).some(key => !["type", "id", "call_id", "output", "status"].includes(key))
        || ["id", "call_id"].some(key => Object.hasOwn(item, key) && typeof item[key] !== "string")
        || (Object.hasOwn(item, "status") && !["in_progress", "completed", "incomplete"].includes(item.status)))
      throw new Error("Unsupported Codex tool result at credential gate");
    if (typeof item.output === "string") return { ...item, output: scrub(item.output) };
    if (Array.isArray(item.output) && item.output.length)
      return { ...item, output: Array.from(item.output, checkPart) };
    throw new Error("Unsupported Codex tool result at credential gate");
  });
  return forward({ ...request, input }, { scanned, changed });
}

/**
 * One sender per logical inference. The controller authenticates the thread
 * for each attempt and supplies a single-send UTF-8 transport. A policy veto
 * is terminal even if the caller retries the same inference.
 */
export function createCodexResponsesSender(session, { turnId, signal } = {}) {
  const requestId = randomUUID();
  const sessionId = session.sessionId;
  let attempt = 0;
  let stopped = false;

  return async (request, redactText, forward, { threadId, allowImageOutput } = {}) => {
    if (!threadId || threadId !== sessionId || session.sessionId !== sessionId || stopped)
      throw new Error("Codex model request requires its active thread");
    // A failed filter or check ends this inference. Allow transport retries only.
    stopped = true;
    return forwardCodexResponses(request, redactText, async (checked, counts) => {
      signal?.throwIfAborted();
      if (typeof checked.toJSON === "function" || typeof checked.model !== "string")
        throw new Error("Expected a Codex Responses JSON request with a model");
      const body = JSON.stringify(checked);
      const result = await session.beforeModelRequest({
        requestId, attempt: ++attempt, model: checked.model, api: "responses",
        body, turnId, sessionId, signal,
      });
      signal?.throwIfAborted();
      if (result?.decision === "block")
        throw new SourceDenied("model.before_request", { sessionId, turnId });
      if (result?.decision !== "continue" || result.coverage !== "checked"
          || session.closed || session.sessionId !== sessionId)
        throw new Error("Codex model request blocked");
      stopped = false;
      return forward(body, counts);
    }, { allowImageOutput });
  };
}
