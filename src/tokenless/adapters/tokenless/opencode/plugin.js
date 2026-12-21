/**
 * Tokenless integration for OpenCode's local plugin API.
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
const HOOK_TIMEOUT_MS = 15_000;
const MAX_HOOK_OUTPUT_BYTES = 1024 * 1024;
const MAX_CACHE_ENTRIES = 256;
const PLUGIN_FILE = fileURLToPath(import.meta.url);
const PLUGIN_DIR = dirname(realpathSync(PLUGIN_FILE));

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

function runHook(runner, hookName, payload) {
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

function toolPayload(input, args, toolResponse) {
  const payload = {
    session_id: input.sessionID,
    tool_use_id: input.callID,
    tool_call_id: input.callID,
    tool_name: input.tool,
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

export const TokenlessPlugin = async () => {
  const runner = findHookRunner();
  const readinessContext = new Map();
  const schemaCache = new Map();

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

      if (input.tool !== "bash" || typeof output.args?.command !== "string") return;
      const rewriteResult = await runHook(runner, "rewrite_hook.py", payload);
      const rewritten = hookSpecificOutput(rewriteResult)?.updatedInput?.command;
      if (typeof rewritten === "string" && rewritten) output.args.command = rewritten;
    },

    "tool.execute.after": async (input, output) => {
      const key = `${input.sessionID}:${input.callID}`;
      const readyContext = readinessContext.get(key);
      readinessContext.delete(key);
      // A failed subtask can reach this hook without a result.
      if (!output) return;

      // OpenCode reads raw MCP content after this hook. Only a single text
      // block has an unambiguous replacement with no structured counterpart.
      const mcp = output.output === undefined;
      if (mcp && (
        output.isError || output.structuredContent !== undefined ||
        !Array.isArray(output.content) || output.content.length !== 1 ||
        output.content[0]?.type !== "text"
      )) return;
      const original = mcp ? output.content[0].text : output.output;
      if (typeof original !== "string") return;
      const payload = toolPayload(input, input.args, original);
      // OpenCode keeps Bash's exit code outside the model-visible text.
      // Forward exit status so Core routes error compression and diagnostics.
      if (input.tool === "bash" && Number.isInteger(output.metadata?.exit)) {
        payload.exit_code = output.metadata.exit;
        if (output.metadata.exit !== 0) {
          payload.is_error = true;
        }
      }
      const result = await runHook(runner, "compress_response_hook.py", payload);
      const hookOutput = hookSpecificOutput(result);
      const compressedOutput = hookOutput?.updatedToolOutput;
      const context = [readyContext, hookOutput?.additionalContext]
        .filter((value) => typeof value === "string" && value)
        .join("\n");
      const text = typeof compressedOutput === "string" && compressedOutput ? compressedOutput : original;
      const updated = prependContext(context, text);
      if (updated === original) return;
      if (mcp) output.content = [{ ...output.content[0], text: updated }];
      else output.output = updated;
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
