/**
 * Tokenless integration for OpenCode's local plugin API (V1 & V2).
 *
 * The adapter translates OpenCode's in-process hooks to the shared Tokenless
 * JSON hook protocol, keeping compression and readiness behavior consistent
 * with the other agent integrations.
 */

import { spawn } from "node:child_process";
import { existsSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";

const AGENT_ID = "opencode";
const PLUGIN_ID = "tokenless";
const HOOK_TIMEOUT_MS = 15_000;
const MAX_HOOK_OUTPUT_BYTES = 1024 * 1024;
const MAX_CACHE_ENTRIES = 256;
const SCHEMA_RECOVERY_TOOL = "tokenless_retrieve";
const SHELL_TOOLS = new Set([
  "bash",
  "shell",
  "exec",
  "terminal",
  "process",
  "run_shell_command",
  "run_in_terminal",
  "get_terminal_output",
  "execute_command",
]);
const PLUGIN_FILE = fileURLToPath(import.meta.url);
const PLUGIN_DIR = dirname(realpathSync(PLUGIN_FILE));

function isShellTool(name) {
  return typeof name === "string" && SHELL_TOOLS.has(name.toLowerCase());
}

function isFile(path) {
  try {
    return existsSync(path) && statSync(path).isFile();
  } catch {
    // Hook discovery is fail-open so unreadable paths never block OpenCode startup.
    return false;
  }
}

function findHookRunner() {
  const adapterDir = process.env.ANOLISA_ADAPTER_DIR;
  const userHome = process.env.HOME && isAbsolute(process.env.HOME) ? process.env.HOME : homedir();
  const candidates = [
    process.env.TOKENLESS_HOOK_RUNNER,
    adapterDir ? join(adapterDir, "common", "hooks", "run-hook.sh") : "",
    // The installed plugin remains beside the shared adapter tree after its
    // global registration symlink is resolved through PLUGIN_FILE.
    join(PLUGIN_DIR, "..", "common", "hooks", "run-hook.sh"),
    join(
      userHome,
      ".local",
      "share",
      "anolisa",
      "adapters",
      "tokenless",
      "common",
      "hooks",
      "run-hook.sh",
    ),
    "/usr/local/share/anolisa/adapters/tokenless/common/hooks/run-hook.sh",
    "/usr/share/anolisa/adapters/tokenless/common/hooks/run-hook.sh",
  ];
  return candidates.find((candidate) => candidate && isFile(candidate)) ?? null;
}

function parseHookOutput(raw) {
  if (!raw.trim()) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

function runHook(runner, hookName, payload, extraEnv = null) {
  if (!runner) return Promise.resolve(null);
  let serialized;
  try {
    serialized = JSON.stringify(payload);
  } catch {
    return Promise.resolve(null);
  }

  return new Promise((resolve) => {
    let stdout = "";
    let stdoutBytes = 0;
    let settled = false;
    let child;
    let timer;
    const ownProcessGroup = process.platform !== "win32";
    try {
      child = spawn("bash", [runner, hookName], {
        env: {
          ...process.env,
          ...(extraEnv ?? {}),
          TOKENLESS_AGENT_ID: AGENT_ID,
        },
        detached: ownProcessGroup,
        stdio: ["pipe", "pipe", "ignore"],
      });
    } catch {
      resolve(null);
      return;
    }

    const finish = (value, terminate = false) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (terminate) {
        // A hook can exit while its descendants still hold stdout open. Kill
        // only our detached group, and do not let inherited pipes pin the host.
        if (ownProcessGroup && child.pid) {
          try {
            process.kill(-child.pid, "SIGKILL");
          } catch {
            child.kill("SIGKILL");
          }
        } else {
          child.kill("SIGKILL");
        }
        child.stdin.destroy();
        child.stdout.destroy();
        child.unref();
      }
      resolve(value);
    };
    timer = setTimeout(() => finish(null, true), HOOK_TIMEOUT_MS);

    child.on("error", () => finish(null));
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      if (settled) return;
      stdoutBytes += Buffer.byteLength(chunk, "utf8");
      if (stdoutBytes > MAX_HOOK_OUTPUT_BYTES) {
        finish(null, true);
        return;
      }
      stdout += chunk;
    });
    child.on("close", (code) => {
      finish(code === 0 ? parseHookOutput(stdout) : null);
    });

    child.stdin.on("error", () => {
      finish(null, true);
    });
    child.stdin.end(serialized);
  });
}

function runRetrieve(hashOrMarker) {
  if (typeof hashOrMarker !== "string" || !hashOrMarker.trim()) {
    return Promise.resolve("");
  }
  const token = hashOrMarker.trim();
  const bin = process.env.TOKENLESS_BIN || "tokenless";
  return new Promise((resolve) => {
    let stdout = "";
    let stdoutBytes = 0;
    let settled = false;
    let child;
    let timer;
    try {
      child = spawn(bin, ["retrieve", token], {
        env: { ...process.env, TOKENLESS_AGENT_ID: AGENT_ID },
        stdio: ["ignore", "pipe", "ignore"],
      });
    } catch {
      resolve("");
      return;
    }
    const finish = (value, terminate = false) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (terminate) {
        child.kill("SIGKILL");
        child.stdout.destroy();
        child.unref();
      }
      resolve(value);
    };
    timer = setTimeout(() => finish("", true), HOOK_TIMEOUT_MS);
    child.on("error", () => finish(""));
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      if (settled) return;
      stdoutBytes += Buffer.byteLength(chunk, "utf8");
      if (stdoutBytes > MAX_HOOK_OUTPUT_BYTES) {
        finish("", true);
        return;
      }
      stdout += chunk;
    });
    child.on("close", (code) => finish(code === 0 ? stdout : ""));
  });
}

function toolPayload(input, args, toolResponse) {
  const callId = input.callID ?? input.id;
  const sessionId = input.sessionID ?? input.sessionId;
  const toolName = input.tool ?? input.name;
  const payload = {
    session_id: sessionId,
    tool_use_id: callId,
    tool_call_id: callId,
    tool_name: toolName,
    tool_input: args ?? {},
  };
  if (toolResponse !== undefined) payload.tool_response = toolResponse;
  return payload;
}

function hookSpecificOutput(result) {
  const output = result?.hookSpecificOutput;
  return output && typeof output === "object" ? output : null;
}

function prependContext(context, content) {
  if (typeof context !== "string" || !context) return content;
  return content ? `${context}\n${content}` : context;
}

// Host codecs carry executable validation; only plain JSON schemas cross the hook boundary.
function isJsonSchema(value) {
  if (typeof value === "boolean") return true;
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function createCacheHelpers() {
  const cacheValue = (cache, key, value) => {
    if (cache.has(key)) {
      cache.delete(key);
    } else if (cache.size >= MAX_CACHE_ENTRIES) {
      cache.delete(cache.keys().next().value);
    }
    cache.set(key, value);
  };

  const cachedValue = (cache, key) => {
    if (!cache.has(key)) return undefined;
    const value = cache.get(key);
    cache.delete(key);
    cache.set(key, value);
    return value;
  };

  return { cacheValue, cachedValue };
}

function extractResultText(target) {
  if (typeof target === "string") return { text: target, kind: "string" };
  if (Array.isArray(target)) {
    const texts = target
      .filter((part) => part && part.type === "text" && typeof part.text === "string")
      .map((part) => part.text);
    if (texts.length > 0) return { text: texts.join("\n"), kind: "parts" };
  }
  return { text: JSON.stringify(target ?? ""), kind: "other" };
}

function applyResultText(container, field, kind, text) {
  if (kind === "parts" && Array.isArray(container[field])) {
    const nonText = container[field].filter((part) => !(part && part.type === "text"));
    container[field] = [{ type: "text", text }, ...nonText];
  } else {
    container[field] = text;
  }
}

export const TokenlessPlugin = async () => {
  const runner = findHookRunner();
  const readinessContext = new Map();
  const schemaCache = new Map();
  const { cacheValue, cachedValue } = createCacheHelpers();

  return {
    "tool.execute.before": async (input, output) => {
      const payload = toolPayload(input, output.args);
      const readyResult = await runHook(runner, "tool_ready_hook.sh", payload);
      if (readyResult?.decision === "block") {
        throw new Error(readyResult.reason || "Tokenless reports that the tool is not ready");
      }

      const readyOutput = hookSpecificOutput(readyResult);
      if (typeof readyOutput?.additionalContext === "string") {
        cacheValue(
          readinessContext,
          `${input.sessionID}:${input.callID}`,
          readyOutput.additionalContext,
        );
      }

      if (!isShellTool(input.tool) || typeof output.args?.command !== "string") return;
      const rewriteResult = await runHook(runner, "rewrite_hook.py", payload);
      const rewritten = hookSpecificOutput(rewriteResult)?.updatedInput?.command;
      if (typeof rewritten === "string" && rewritten) output.args.command = rewritten;
    },

    "tool.execute.after": async (input, output) => {
      const key = `${input.sessionID}:${input.callID}`;
      const readyContext = readinessContext.get(key);
      readinessContext.delete(key);

      const payload = toolPayload(input, input.args, output.output);
      // OpenCode keeps shell's exit code outside the model-visible text.
      // Forward exit status so Core routes error compression and diagnostics.
      if (isShellTool(input.tool) && Number.isInteger(output.metadata?.exit)) {
        payload.exit_code = output.metadata.exit;
        if (output.metadata.exit !== 0) {
          payload.is_error = true;
        }
      }
      const result = await runHook(runner, "compress_response_hook.py", payload);
      const hookOutput = hookSpecificOutput(result);
      const compressedOutput = hookOutput?.updatedToolOutput;
      if (typeof compressedOutput === "string") {
        output.output = compressedOutput;
      }
      const context = [readyContext, hookOutput?.additionalContext]
        .filter((value) => typeof value === "string" && value)
        .join("\n");
      output.output = prependContext(context, output.output);
    },

    "tool.definition": async (input, output) => {
      const schemaField = output.jsonSchema !== undefined ? "jsonSchema" : "parameters";
      const parameters = output[schemaField];
      // Older hosts expose only a runtime codec. Leave it intact until they expose a JSON schema.
      if (!isJsonSchema(parameters)) return;
      const declaration = {
        name: input.toolID,
        description: output.description,
        parameters,
      };
      let cacheKey;
      try {
        cacheKey = JSON.stringify(declaration);
      } catch {
        return;
      }
      let tools = cachedValue(schemaCache, cacheKey);
      if (!tools) {
        const result = await runHook(runner, "compress_schema_hook.py", {
          llm_request: { config: { tools: [declaration] } },
        });
        tools = hookSpecificOutput(result)?.llm_request?.config?.tools;
        if (Array.isArray(tools)) cacheValue(schemaCache, cacheKey, tools);
      }
      if (!Array.isArray(tools) || tools.length !== 1 || tools[0]?.name !== input.toolID) {
        return;
      }

      if (typeof tools[0].description === "string") output.description = tools[0].description;
      if (isJsonSchema(tools[0].parameters)) {
        output[schemaField] = JSON.parse(JSON.stringify(tools[0].parameters));
      }
    },
  };
};

export async function setup(ctx) {
  const runner = findHookRunner();
  const readinessContext = new Map();
  const schemaCache = new Map();
  const { cacheValue, cachedValue } = createCacheHelpers();
  let recoveryRegistered = false;

  if (typeof ctx?.tool?.register === "function") {
    try {
      await ctx.tool.register({
        name: SCHEMA_RECOVERY_TOOL,
        description:
          "Retrieve full uncompressed text for a Tokenless truncation marker or hash.",
        input: {
          type: "object",
          properties: {
            hash_or_marker: {
              type: "string",
              description: "Hash or truncation marker returned by Tokenless.",
            },
          },
          required: ["hash_or_marker"],
        },
        execute: async (args) => runRetrieve(args?.hash_or_marker),
      });
      recoveryRegistered = true;
    } catch {
      recoveryRegistered = false;
    }
  }

  if (typeof ctx?.tool?.hook === "function") {
    ctx.tool.hook("execute.before", async (event, output) => {
      const target = output ?? event;
      const args = target?.args ?? event?.args ?? {};
      const toolName = event?.tool ?? event?.name;
      const callId = event?.id ?? event?.callID;
      const sessionId = event?.sessionID ?? event?.sessionId;
      const payload = toolPayload(event, args);

      const readyResult = await runHook(runner, "tool_ready_hook.sh", payload);
      if (readyResult?.decision === "block") {
        throw new Error(readyResult.reason || "Tokenless reports that the tool is not ready");
      }

      const readyOutput = hookSpecificOutput(readyResult);
      if (typeof readyOutput?.additionalContext === "string") {
        cacheValue(readinessContext, `${sessionId}:${callId}`, readyOutput.additionalContext);
      }

      if (!isShellTool(toolName) || typeof args?.command !== "string") return;
      const rewriteResult = await runHook(runner, "rewrite_hook.py", payload);
      const rewritten = hookSpecificOutput(rewriteResult)?.updatedInput?.command;
      if (typeof rewritten === "string" && rewritten) args.command = rewritten;
    });

    ctx.tool.hook("execute.after", async (event, output) => {
      const target = output ?? event?.result ?? event;
      const toolName = event?.tool ?? event?.name;
      const callId = event?.id ?? event?.callID;
      const sessionId = event?.sessionID ?? event?.sessionId;
      const key = `${sessionId}:${callId}`;
      const readyContext = readinessContext.get(key);
      readinessContext.delete(key);

      const field =
        target && Object.prototype.hasOwnProperty.call(target, "content") ? "content" : "output";
      const { text: rawText, kind } = extractResultText(target?.[field]);
      const payload = toolPayload(event, event?.args, rawText);
      const exitCode = target?.metadata?.exit ?? target?.exitCode;
      if (isShellTool(toolName) && Number.isInteger(exitCode)) {
        payload.exit_code = exitCode;
        if (exitCode !== 0) {
          payload.is_error = true;
        }
      }

      const result = await runHook(runner, "compress_response_hook.py", payload);
      const hookOutput = hookSpecificOutput(result);
      let finalText = rawText;
      if (typeof hookOutput?.updatedToolOutput === "string") {
        finalText = hookOutput.updatedToolOutput;
      }
      const context = [readyContext, hookOutput?.additionalContext]
        .filter((value) => typeof value === "string" && value)
        .join("\n");
      finalText = prependContext(context, finalText);
      if (target && finalText !== rawText) {
        applyResultText(target, field, kind, finalText);
      }
    });
  }

  if (typeof ctx?.session?.hook === "function") {
    ctx.session.hook("context", async (event) => {
      const toolMap = event?.tools;
      if (!toolMap || typeof toolMap !== "object") return;
      const entries = [];
      const declarations = [];
      for (const [name, entry] of Object.entries(toolMap)) {
        if (!entry || typeof entry !== "object") continue;
        const schemaField =
          entry.input !== undefined
            ? "input"
            : entry.jsonSchema !== undefined
              ? "jsonSchema"
              : "parameters";
        const parameters = entry[schemaField];
        if (!isJsonSchema(parameters)) continue;
        entries.push({ name, entry, schemaField });
        declarations.push({
          name,
          description: entry.description,
          parameters,
        });
      }
      if (declarations.length === 0) return;

      let cacheKey;
      try {
        cacheKey = JSON.stringify({ recoveryRegistered, declarations });
      } catch {
        return;
      }
      let compressed = cachedValue(schemaCache, cacheKey);
      if (!compressed) {
        const extraEnv = recoveryRegistered
          ? { TOKENLESS_SCHEMA_RECOVERY_TOOL: SCHEMA_RECOVERY_TOOL }
          : null;
        const result = await runHook(
          runner,
          "compress_schema_hook.py",
          { llm_request: { config: { tools: declarations } } },
          extraEnv,
        );
        compressed = hookSpecificOutput(result)?.llm_request?.config?.tools;
        if (Array.isArray(compressed)) cacheValue(schemaCache, cacheKey, compressed);
      }
      if (!Array.isArray(compressed)) return;

      const byName = new Map(
        compressed.filter((item) => item?.name).map((item) => [item.name, item]),
      );
      for (const { name, entry, schemaField } of entries) {
        const updated = byName.get(name);
        if (!updated) continue;
        // Mutate entry objects in place so OpenCode Core preserves object identity.
        if (typeof updated.description === "string") {
          entry.description = updated.description;
        }
        if (isJsonSchema(updated.parameters)) {
          entry[schemaField] = JSON.parse(JSON.stringify(updated.parameters));
        }
      }
    });
  }
}

export default {
  id: PLUGIN_ID,
  setup,
  server: TokenlessPlugin,
};
