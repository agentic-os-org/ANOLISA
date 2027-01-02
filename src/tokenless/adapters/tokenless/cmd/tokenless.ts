/**
 * Tokenless mod for Command Code (`cmd`).
 *
 * Command Code discovers this file under ~/.commandcode/mods — the installer
 * symlinks it there — and compiles it with jiti, so it ships with no build
 * step. The mod name cmd derives from the file name, `tokenless`, is what
 * `cmd mods list` prints and what `cmd mods disable tokenless` accepts.
 *
 * It stays inside the plain ES module subset on purpose: the shared adapter
 * suite loads these exact bytes as an ES module, and jiti accepts them
 * unchanged. Types live in the JSDoc below rather than in annotations.
 *
 * Wiring: cmd exposes two mutating tool hooks and no tool-schema seam, so this
 * mod delivers readiness gating, RTK command rewriting and response
 * compression (including TOON) — never schema compression.
 *
 *   beforeToolCall -> tool_ready_hook.sh (may block) + rewrite_hook.py
 *   afterToolCall  -> compress_response_hook.py (may replace the result)
 *
 * Everything fails open. A missing runner, a hook timeout, or an oversized or
 * undecodable reply leaves the tool call exactly as cmd would have run it: a
 * Tokenless fault must never cost the user a tool call.
 */

import { spawn } from "node:child_process";
import { existsSync, lstatSync, readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";

/** Stats attribution: `tokenless stats list` reports these savings as cmd. */
export const AGENT_ID = "cmd";

const HOOK_TIMEOUT_MS = 15_000;
const MAX_HOOK_OUTPUT_BYTES = 1024 * 1024;

// cmd's shell tools. `shell_command` is the wire name the TUI shows as `bash`;
// `powershell` is the Windows-native sibling and carries the same `command`
// field, so one rewrite path covers both.
const SHELL_TOOLS = new Set(["shell_command", "powershell"]);

// cmd threads the session through AgentState (`createAgentState` seeds
// `sessionId`). The pre/post pair keys the RTK optimization state on
// (agent, session, tool call), so fall back to a per-process constant rather
// than an empty string when a host build omits it: the two hooks must agree.
const PROCESS_SESSION_ID = `cmd-${process.pid}`;

/** The file name every registration of this mod uses, and the name cmd derives. */
const MOD_FILE_NAME = "tokenless.ts";

/** The dispatcher's location below an `adapters/tokenless` directory. */
const HOOK_RUNNER_RELPATH = join("common", "hooks", "run-hook.sh");

/**
 * The shared dispatcher belonging to an adapter tree's `cmd` directory.
 *
 * @param {string} cmdDir absolute `.../adapters/tokenless/cmd`
 * @returns {string} absolute `.../adapters/tokenless/common/hooks/run-hook.sh`
 */
function runnerBeside(cmdDir) {
  return join(cmdDir, "..", HOOK_RUNNER_RELPATH);
}

/**
 * The adapter directory this mod was loaded from.
 *
 * When cmd hands jiti the symlink path it discovered under ~/.commandcode/mods,
 * `import.meta.url` names a real file and realpathSync walks back to the
 * installed adapter tree, where the shared hooks live beside it. Any failure
 * degrades to "" and the registered-location candidates below take over.
 *
 * @returns {string} absolute directory, or "" when it cannot be determined
 */
function moduleDir() {
  try {
    return dirname(realpathSync(fileURLToPath(import.meta.url)));
  } catch {
    return "";
  }
}

const MODULE_DIR = moduleDir();

/**
 * The directory `import.meta.url` names, whether or not that file exists.
 *
 * Unlike moduleDir() this does not resolve symlinks and does not need the file
 * to exist, so it survives a host that evaluates the mod's bytes under a
 * filename of its own choosing. See owningCmdDir() for what it is used for.
 *
 * @returns {string} absolute directory, or "" when it cannot be determined
 */
function moduleNameDir() {
  try {
    return dirname(fileURLToPath(import.meta.url));
  } catch {
    return "";
  }
}

const MODULE_NAME_DIR = moduleNameDir();

/**
 * @returns {string} the home directory cmd resolves `~/.commandcode` from
 */
function userHomeDir() {
  return process.env.HOME && isAbsolute(process.env.HOME) ? process.env.HOME : homedir();
}

/**
 * @param {string} entry a configured mod path, possibly `~`-relative
 * @param {string} home absolute home directory
 * @returns {string} absolute path, or "" when the entry cannot be resolved
 */
function absoluteModPath(entry, home) {
  if (isAbsolute(entry)) return entry;
  if (entry === "~") return home;
  if (entry.startsWith("~/")) return join(home, entry.slice(2));
  // A bare relative entry has no defined base in cmd's settings: guess none.
  return "";
}

/**
 * The extra mod files cmd's own `mods.paths` setting registers.
 *
 * The setting lists mod **files**, not the directories holding them: a
 * directory entry makes the host report `configured mod path not found` and
 * load nothing. Neither TOKENLESS_CMD_MODS_DIR nor COMMANDCODE_HOME reaches the
 * host, so a link the installer placed outside `~/.commandcode/mods` is only
 * loaded — and only findable from here — once that link is listed in the
 * settings file.
 *
 * @param {string} cmdHome absolute `~/.commandcode`
 * @param {string} home absolute home directory
 * @returns {string[]} absolute mod paths, empty when unset or unreadable
 */
function configuredModPaths(cmdHome, home) {
  let settings;
  try {
    settings = JSON.parse(readFileSync(join(cmdHome, "settings.json"), "utf8"));
  } catch {
    // No settings file, or one this mod may not read: the default mods
    // directory is still consulted by the caller.
    return [];
  }
  const listed = settings?.mods?.paths;
  if (!Array.isArray(listed)) return [];
  const paths = [];
  for (const entry of listed) {
    if (typeof entry !== "string" || !entry) continue;
    const modPath = absoluteModPath(entry, home);
    if (modPath) paths.push(modPath);
  }
  return paths;
}

/**
 * The adapter tree a registered mod path belongs to.
 *
 * Two registration shapes count, and they are told apart because they carry
 * different amounts of evidence:
 *
 * - a **link**, which is what install.sh creates and what the RPM erase script
 *   expects to remove. The link is itself the proof of a deliberate
 *   registration, so it binds to the tree it points into even when that tree's
 *   dispatcher has gone missing. The target's own name does not matter: the
 *   host derives the mod name from the link.
 * - the **file shipped inside an adapter tree**, which a host can register in
 *   `mods.paths` directly. That binds only when the tree is really there — the
 *   shared hooks directory beside `cmd/` — so a hand-made copy dropped into a
 *   mods directory identifies no install and stays eligible for the FHS
 *   fallback, rather than binding the hooks to a directory that never was one.
 *
 * Anything else, a directory entry left over from the older "list the mods
 * directory" wording say, is not a registration of this mod at all.
 *
 * @param {string} modPath a mod path the host may have registered
 * @returns {string} its `.../adapters/tokenless/cmd`, or "" when unregistered
 */
function installDirOf(modPath) {
  if (!modPath || !isAbsolute(modPath)) return "";
  let entry;
  try {
    entry = lstatSync(modPath);
  } catch {
    return ""; // nothing registered here
  }

  if (entry.isSymbolicLink()) {
    let installed;
    try {
      installed = realpathSync(modPath);
    } catch {
      return ""; // the link dangles, e.g. after a package erase
    }
    return isFile(installed) ? dirname(installed) : "";
  }

  if (!entry.isFile()) return "";
  const cmdDir = dirname(modPath);
  return isDirectory(join(cmdDir, "..", "common", "hooks")) ? cmdDir : "";
}

/**
 * The install this mod was loaded from, as its `cmd` directory.
 *
 * Three routes, first hit wins:
 *
 *   1. `import.meta.url` resolved to a real file whose tree still has a
 *      dispatcher — the host named the path it loaded.
 *   2. the directory `import.meta.url` names holds a registered `tokenless.ts`.
 *      cmd 1.93.6 reads a mod's bytes and evaluates them under a synthetic
 *      filename derived from the path it registered — `tokenless.ts` runs as
 *      `tokenless.load-1.ts` — so that file never exists and route 1 cannot
 *      fire, but its directory is still the registration the name came from.
 *      This is what binds a mod registered as the file shipped inside its own
 *      adapter tree, which has no link to follow.
 *   3. a location the host scans holds a registered `tokenless.ts`, for a host
 *      that names the evaluated module after somewhere else again.
 *
 * Whichever route resolves first owns this mod for the whole process. That is
 * deliberate: with two installs registered, borrowing the other tree's
 * dispatcher would run another install's hooks and let its replacement reach
 * the model, so a registration that identifies an install binds to it even
 * when that install's dispatcher is gone.
 *
 * @returns {string} the owning `.../adapters/tokenless/cmd`, or "" when unknown
 */
function owningCmdDir() {
  if (MODULE_DIR && isFile(runnerBeside(MODULE_DIR))) return MODULE_DIR;
  const fromName = installDirOf(join(MODULE_NAME_DIR, MOD_FILE_NAME));
  if (fromName) return fromName;
  const home = userHomeDir();
  const cmdHome = join(home, ".commandcode");
  const registrations = [
    join(cmdHome, "mods", MOD_FILE_NAME),
    ...configuredModPaths(cmdHome, home),
  ];
  for (const modPath of registrations) {
    const install = installDirOf(modPath);
    if (install) return install;
  }
  return "";
}

/**
 * @param {string} path
 * @returns {boolean} true when `path` is a readable regular file
 */
function isFile(path) {
  try {
    return existsSync(path) && statSync(path).isFile();
  } catch {
    // Hook discovery is fail-open so an unreadable path never blocks startup.
    return false;
  }
}

/**
 * @param {string} path
 * @returns {boolean} true when `path` is a readable directory
 */
function isDirectory(path) {
  try {
    return existsSync(path) && statSync(path).isDirectory();
  } catch {
    return false;
  }
}

/**
 * Locate the shared hook dispatcher.
 *
 * An explicit override wins outright. Otherwise the install this mod was loaded
 * from decides: its own dispatcher, or nothing at all. Only when no
 * registration identifies an install — the mod's bytes were loaded from
 * somewhere cmd never scanned — do the FHS defaults get a look in.
 *
 * Returning null is a real outcome, not a gap: every caller fails open, so the
 * host keeps its own tool call and result instead of another install's.
 *
 * @returns {string | null} run-hook.sh path, or null when Tokenless is absent
 */
export function findHookRunner() {
  const override = process.env.TOKENLESS_HOOK_RUNNER;
  if (override && isFile(override)) return override;

  const adapterDir = process.env.ANOLISA_ADAPTER_DIR;
  if (adapterDir) {
    const configured = join(adapterDir, HOOK_RUNNER_RELPATH);
    if (isFile(configured)) return configured;
  }

  const owner = owningCmdDir();
  if (owner) {
    // Bound to one install: a missing dispatcher means "no Tokenless here",
    // never "whichever tree happens to have one".
    const own = runnerBeside(owner);
    return isFile(own) ? own : null;
  }

  const unregistered = [
    join(
      userHomeDir(),
      ".local",
      "share",
      "anolisa",
      "adapters",
      "tokenless",
      HOOK_RUNNER_RELPATH,
    ),
    "/usr/local/share/anolisa/adapters/tokenless/common/hooks/run-hook.sh",
    "/usr/share/anolisa/adapters/tokenless/common/hooks/run-hook.sh",
  ];
  return unregistered.find((candidate) => isFile(candidate)) ?? null;
}

/**
 * @param {string} raw hook stdout
 * @returns {Record<string, unknown> | null} decoded JSON object, or null
 */
function parseHookOutput(raw) {
  if (!raw.trim()) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * Run one shared hook over the JSON protocol and decode its reply.
 *
 * @param {string | null} runner run-hook.sh path, or null to skip
 * @param {string} hookName hook script basename
 * @param {Record<string, unknown>} payload protocol request
 * @returns {Promise<Record<string, unknown> | null>} reply, or null on any fault
 */
export function runHook(runner, hookName, payload) {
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

/**
 * @param {{ sessionId?: unknown } | undefined} state cmd's AgentState
 * @returns {string} the session id both hooks of one call agree on
 */
function sessionIdOf(state) {
  const value = state?.sessionId;
  return typeof value === "string" && value ? value : PROCESS_SESSION_ID;
}

/**
 * Translate one cmd tool-call event into the shared protocol payload.
 *
 * The hooks resolve the call id from `tool_use_id` first, so cmd's
 * `toolCallId` is written into that slot and kept under its Protocol v2 name
 * for readers that expect it.
 *
 * @param {Record<string, any>} call beforeToolCall / afterToolCall event
 * @param {unknown} [toolResponse] model-visible result, post_tool only
 * @returns {Record<string, unknown>} protocol request payload
 */
export function toolPayload(call, toolResponse) {
  const payload = {
    session_id: sessionIdOf(call?.state),
    tool_use_id: call?.toolCallId ?? "",
    tool_call_id: call?.toolCallId ?? "",
    tool_name: call?.toolName ?? "",
    tool_input: call?.input && typeof call.input === "object" ? call.input : {},
  };
  if (toolResponse !== undefined) payload.tool_response = toolResponse;
  return payload;
}

/**
 * @param {Record<string, any> | null} result decoded hook reply
 * @returns {Record<string, any> | null} its hookSpecificOutput object
 */
function hookSpecificOutput(result) {
  const output = result?.hookSpecificOutput;
  return output && typeof output === "object" ? output : null;
}

/**
 * @param {unknown} block
 * @returns {boolean} true for a `{ type: "text", text: string }` block
 */
function isTextBlock(block) {
  return (
    !!block && typeof block === "object" && block.type === "text" && typeof block.text === "string"
  );
}

/**
 * Whether a non-text block separates two text blocks of a result.
 *
 * Compression folds every text block into one string, which only reads back
 * correctly while those blocks are contiguous. `[text, image, text]` — a
 * caption, the image it describes, then the next caption — loses that pairing
 * when folded, so such a result is reported here and left alone.
 *
 * @param {unknown} result cmd's `afterToolCall` result
 * @returns {boolean} true when text and non-text blocks interleave
 */
function hasInterleavedText(result) {
  if (!Array.isArray(result)) return false;
  let sawText = false;
  let sawGap = false;
  for (const block of result) {
    if (isTextBlock(block)) {
      if (sawGap) return true;
      sawText = true;
    } else if (sawText) {
      sawGap = true;
    }
  }
  return false;
}

/**
 * The model-visible text of a cmd tool result.
 *
 * cmd normalizes a result through its own `normalizeToolResultContent`, so a
 * hook sees a string, an array of content blocks, or an arbitrary JSON value.
 * Only the first two carry text Tokenless may shrink.
 *
 * @param {unknown} result cmd's `afterToolCall` result
 * @returns {string | null} the text, or null when there is none to compress
 */
export function resultText(result) {
  if (typeof result === "string") return result;
  if (Array.isArray(result)) {
    const texts = result.filter(isTextBlock).map((block) => block.text);
    return texts.length ? texts.join("\n") : null;
  }
  return null;
}

/**
 * Rebuild a tool result with its text replaced, preserving the incoming shape.
 *
 * Non-text blocks (images, custom entries) keep their position; the first text
 * block carries the compressed text and the remaining ones are dropped, since
 * their content was folded into it. That fold is only sound while the text
 * blocks are contiguous, so an interleaved result is refused instead of being
 * rebuilt into something the model would misread.
 *
 * @param {unknown} result cmd's `afterToolCall` result
 * @param {string} text compressed replacement
 * @returns {unknown} the rewritten result, or null when it must stay as it is
 */
export function withReplacedText(result, text) {
  if (typeof result === "string") return text;
  if (!Array.isArray(result) || hasInterleavedText(result)) return null;
  let placed = false;
  const rebuilt = [];
  for (const block of result) {
    if (!isTextBlock(block)) {
      rebuilt.push(block);
      continue;
    }
    if (placed) continue;
    placed = true;
    rebuilt.push({ ...block, text });
  }
  return placed ? rebuilt : null;
}

/**
 * Build the ModHooks object Tokenless registers through `cmd.hooks(...)`.
 *
 * @param {{ runner?: string | null }} [options] test seam for the hook runner
 * @returns {Record<string, (call: Record<string, any>) => Promise<any>>} mod hooks
 */
export function createTokenlessHooks(options = {}) {
  const runner = options.runner !== undefined ? options.runner : findHookRunner();

  return {
    /**
     * Gate the call on readiness, then rewrite a shell command for RTK.
     *
     * @param {Record<string, any>} call `{ toolCallId, toolName, input, state }`
     * @returns {Promise<object | undefined>} cmd's beforeToolCall output
     */
    async beforeToolCall(call) {
      const payload = toolPayload(call);

      // Readiness first: a blocked call never reaches the rewrite hook, and
      // cmd turns the block reason into the tool_result the model sees.
      const readyResult = await runHook(runner, "tool_ready_hook.sh", payload);
      if (readyResult?.decision === "block") {
        const reason = readyResult.reason;
        return {
          block: true,
          additionalContext:
            typeof reason === "string" && reason
              ? reason
              : "Tokenless reports that the tool is not ready",
        };
      }

      const output = {};
      let opinion = false;

      const readyContext = hookSpecificOutput(readyResult)?.additionalContext;
      if (typeof readyContext === "string" && readyContext) {
        // cmd appends a beforeToolCall additionalContext to the tool_result
        // after execution, so this side caches nothing across the two hooks.
        output.additionalContext = readyContext;
        opinion = true;
      }

      const command = call?.input?.command;
      if (SHELL_TOOLS.has(call?.toolName) && typeof command === "string" && command) {
        const rewriteResult = await runHook(runner, "rewrite_hook.py", payload);
        const rewritten = hookSpecificOutput(rewriteResult)?.updatedInput?.command;
        if (typeof rewritten === "string" && rewritten && rewritten !== command) {
          // cmd replaces the input wholesale and chains it into the next mod,
          // so every other field has to be carried over.
          output.input = { ...call.input, command: rewritten };
          opinion = true;
        }
      }

      return opinion ? output : undefined;
    },

    /**
     * Compress the model-visible result and forward additive diagnostics.
     *
     * @param {Record<string, any>} call `{ ..., result, isError }`
     * @returns {Promise<object | undefined>} cmd's afterToolCall output
     */
    async afterToolCall(call) {
      const incoming = call?.result;

      // Folded text only reads back correctly while the text blocks are
      // contiguous: `[text "Image A:", image A, text "Image B:", image B]`
      // would collapse into one combined caption followed by both images and
      // the model would lose the text-to-image pairing. Leave such a result
      // exactly as cmd produced it, and skip the hook so Core records no
      // saving that never reached the model.
      if (hasInterleavedText(incoming)) return undefined;

      const text = resultText(incoming);
      if (text === null) return undefined;

      // Send the extracted text, not the block envelope: Core measures and
      // compresses what the model actually reads.
      const payload = toolPayload(call, text);
      if (call?.isError === true) payload.is_error = true;

      const result = await runHook(runner, "compress_response_hook.py", payload);
      const hookOutput = hookSpecificOutput(result);
      const output = {};
      let opinion = false;

      const compressed = hookOutput?.updatedToolOutput;
      if (typeof compressed === "string" && compressed) {
        const content = withReplacedText(incoming, compressed);
        if (content !== null) {
          output.content = content;
          opinion = true;
        }
      }

      const context = hookOutput?.additionalContext;
      if (typeof context === "string" && context) {
        // cmd appends this as its own text block after `content`.
        output.additionalContext = context;
        opinion = true;
      }

      return opinion ? output : undefined;
    },
  };
}

/**
 * The mod factory cmd calls with its ModApi.
 *
 * @param {{ hooks: (hooks: object) => { dispose: () => void } }} cmd ModApi
 * @returns {void}
 */
export default function tokenless(cmd) {
  cmd.hooks(createTokenlessHooks());
}
