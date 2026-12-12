#!/usr/bin/env node
/**
 * Behavioural tests for the Command Code (cmd) Tokenless mod.
 *
 * cmd compiles mods with jiti, so the shipped `tokenless.ts` deliberately
 * stays inside the plain ES module subset. That is the invariant this suite
 * depends on: it loads the shipped bytes verbatim under a `.mjs` name, with no
 * TypeScript loader, and drives them through a fake shared hook runner. A mod
 * that grows TypeScript-only syntax fails here before it ships.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import nodeModule from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

const sandbox = mkdtempSync(join(tmpdir(), "tokenless-cmd-mod-"));
const adapterRoot = join(sandbox, "adapters", "tokenless");
const runner = join(sandbox, "hook runner.sh");
const log = join(sandbox, "hooks.log");

const modSource = new URL("../adapters/tokenless/cmd/tokenless.ts", import.meta.url);

/** Load the shipped mod bytes as an ES module and return its namespace. */
async function loadMod() {
  const staged = join(sandbox, `tokenless-${Date.now()}-${Math.random().toString(36).slice(2)}.mjs`);
  copyFileSync(modSource, staged);
  return import(pathToFileURL(staged).href);
}

/**
 * Lay out an installed adapter tree, as a custom `PREFIX` install would.
 *
 * @param {string} treeRoot the prefix's `adapters/tokenless` directory
 * @returns {string} the shared run-hook.sh that belongs to it
 */
function stageAdapterTree(treeRoot) {
  mkdirSync(join(treeRoot, "cmd"), { recursive: true });
  mkdirSync(join(treeRoot, "common", "hooks"), { recursive: true });
  copyFileSync(modSource, join(treeRoot, "cmd", "tokenless.ts"));
  copyFileSync(runner, join(treeRoot, "common", "hooks", "run-hook.sh"));
  return join(treeRoot, "common", "hooks", "run-hook.sh");
}

writeFileSync(
  runner,
  `#!/usr/bin/env bash
set -euo pipefail
hook="\${1:?hook name required}"
payload="$(cat)"
printf '%s\\t%s\\tagent=%s\\n' "$hook" "$payload" "\${TOKENLESS_AGENT_ID:-unset}" >> "$TOKENLESS_TEST_LOG"
case "$hook" in
  tool_ready_hook.sh)
    case "\${TOKENLESS_TEST_READY:-}" in
      block) printf '%s\\n' '{"decision":"block","reason":"missing required dependency"}' ;;
      block-noreason) printf '%s\\n' '{"decision":"block"}' ;;
      partial) printf '%s\\n' '{"hookSpecificOutput":{"additionalContext":"[tokenless:ready] partial"}}' ;;
      *) printf '%s\\n' '{}' ;;
    esac
    ;;
  rewrite_hook.py)
    case "\${TOKENLESS_TEST_REWRITE:-}" in
      none) printf '%s\\n' '{}' ;;
      same) printf '%s\\n' '{"hookSpecificOutput":{"updatedInput":{"command":"git status"}}}' ;;
      *) printf '%s\\n' '{"hookSpecificOutput":{"updatedInput":{"command":"rtk git status"}}}' ;;
    esac
    ;;
  compress_response_hook.py)
    case "\${TOKENLESS_TEST_RESPONSE:-}" in
      empty) printf '%s\\n' '{}' ;;
      context) printf '%s\\n' '{"hookSpecificOutput":{"additionalContext":"[tokenless:env] warning"}}' ;;
      *) printf '%s\\n' '{"hookSpecificOutput":{"updatedToolOutput":"compressed-response","additionalContext":"[tokenless:env] warning"}}' ;;
    esac
    ;;
  *) printf '%s\\n' '{}' ;;
esac
`,
);
mkdirSync(join(adapterRoot, "common", "hooks"), { recursive: true });
copyFileSync(runner, join(adapterRoot, "common", "hooks", "run-hook.sh"));

function hookCalls() {
  try {
    return readFileSync(log, "utf8")
      .split("\n")
      .filter(Boolean)
      .map((line) => {
        const [hook, payload, agent] = line.split("\t");
        return { hook, payload: JSON.parse(payload), agent: agent.replace(/^agent=/, "") };
      });
  } catch {
    return [];
  }
}

function clearLog() {
  writeFileSync(log, "");
}

const mod = await loadMod();
const hooks = mod.createTokenlessHooks({ runner });

try {
  // -- the mod factory cmd requires -----------------------------------------
  assert.equal(typeof mod.default, "function", "cmd needs a default-export factory");
  assert.equal(mod.AGENT_ID, "cmd", "stats attribution must be agent=cmd");

  const registered = [];
  mod.default({
    hooks(value) {
      registered.push(value);
      return { dispose() {} };
    },
  });
  assert.equal(registered.length, 1, "the factory registers its hooks once");
  assert.deepEqual(
    Object.keys(registered[0]).sort(),
    ["afterToolCall", "beforeToolCall"],
    "cmd's ModApi exposes exactly these two mutating tool hooks",
  );

  // -- hook runner discovery -------------------------------------------------
  const discovered = spawnSync(
    process.execPath,
    ["--input-type=module", "--eval", `
      import { copyFileSync, mkdirSync } from "node:fs";
      mkdirSync(${JSON.stringify(join(adapterRoot, "cmd"))}, { recursive: true });
      copyFileSync(
        ${JSON.stringify(new URL("../adapters/tokenless/cmd/tokenless.ts", import.meta.url).pathname)},
        ${JSON.stringify(join(adapterRoot, "cmd", "tokenless.mjs"))},
      );
      const placed = await import(${JSON.stringify(pathToFileURL(join(adapterRoot, "cmd", "tokenless.mjs")).href)});
      console.log(placed.findHookRunner() ?? "null");
    `],
    {
      encoding: "utf8",
      env: { ...process.env, TOKENLESS_HOOK_RUNNER: "", ANOLISA_ADAPTER_DIR: "", HOME: sandbox },
    },
  );
  assert.equal(discovered.status, 0, discovered.stderr);
  assert.equal(
    discovered.stdout.trim(),
    join(adapterRoot, "common", "hooks", "run-hook.sh"),
    "the mod finds the shared runner beside it in the adapter tree",
  );

  // Registering a mod means symlinking it, and creating a symlink needs a
  // privilege Windows does not grant an unprivileged user, so this block sits
  // behind the same platform guard as the hook-timeout test below.
  if (process.platform !== "win32") {
    // -- hook runner discovery under the host's own load shape -----------------
    // cmd 1.93.6 does not import the link it discovered. It reads the mod's
    // bytes and evaluates them with jiti under a synthetic filename derived from
    // that link, so `tokenless.ts` runs as `tokenless.load-1.ts` — a path nothing
    // ever creates, which is why `import.meta.url` cannot be realpath'd. The
    // loader below reproduces exactly that split: source from the installed
    // link, module identity from a file that does not exist.
    const syntheticLoader = join(sandbox, "synthetic-mod-loader.mjs");
    const loaderLog = join(sandbox, "synthetic-load.log");
    writeFileSync(loaderLog, "");
    writeFileSync(
      syntheticLoader,
      `import { appendFileSync, readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const source = process.env.TOKENLESS_TEST_MOD_SOURCE;
const synthetic = pathToFileURL(process.env.TOKENLESS_TEST_SYNTHETIC_PATH).href;

export async function resolve(specifier, context, next) {
  if (specifier === "tokenless-synthetic") {
    return { url: synthetic, format: "module", shortCircuit: true };
  }
  return next(specifier, context);
}

export async function load(url, context, next) {
  if (url === synthetic) {
    // The identity handed out here is what becomes the module's
    // \`import.meta.url\`, so record it: the assertions below need proof the
    // bytes really ran under the name the caller asked for.
    appendFileSync(process.env.TOKENLESS_TEST_LOADER_LOG, \`\${url}\\n\`);
    return { format: "module", source: readFileSync(source, "utf8"), shortCircuit: true };
  }
  return next(url, context);
}
  `,
    );
    const syntheticProbe = `
      import nodeModule from "node:module";
      import { pathToFileURL } from "node:url";
      if (typeof nodeModule.register === "function") {
        nodeModule.register(pathToFileURL(process.env.TOKENLESS_TEST_LOADER));
      }
      const placed = await import("tokenless-synthetic");
      console.log(placed.findHookRunner() ?? "null");
    `;
    // Appended to the probe by the cases that also need to see what the hooks
    // do with the runner discovery returned. Line two of stdout, so the
    // runner-only cases above keep reading line one.
    const hookReplayTrailer = `
      const replayed = placed.createTokenlessHooks();
      const before = await replayed.beforeToolCall({
        toolCallId: "call-replay", toolName: "shell_command",
        input: { command: "git status" }, state: { sessionId: "s-replay" },
      });
      const after = await replayed.afterToolCall({
        toolCallId: "call-replay", toolName: "shell_command",
        input: { command: "git status" }, result: "uncompressed result text",
        state: { sessionId: "s-replay" },
      });
      console.log(JSON.stringify({ before: before ?? null, after: after ?? null }));
    `;
    // `module.register` is the supported seam; the flag is only for a node old
    // enough to lack it, so one code path covers every version CI runs.
    const loaderArgs =
      typeof nodeModule.register === "function"
        ? []
        : [`--experimental-loader=${pathToFileURL(syntheticLoader).href}`];

    /**
     * Evaluate the installed mod under a caller-chosen filename and report the
     * runner it discovers, plus the module identity it was actually given.
     *
     * The filename is the host's synthetic name in one case and the
     * registration's own path in the other; neither goes through node's
     * extension check, which rejects `.ts` outright before 22.6 (CI runs 20).
     *
     * @param {string} link the registered mod the host would read bytes from
     * @param {string} evaluatedPath the identity the host evaluates them under
     * @param {Record<string, string>} env HOME and friends for the child
     * @param {string} [trailer] extra probe lines, e.g. a hook replay
     * @returns {{ runner: string, servedUrl: string, extra: string }}
     */
    function discoverEvaluatedAs(link, evaluatedPath, env, trailer = "") {
      writeFileSync(loaderLog, "");
      const child = spawnSync(
        process.execPath,
        [...loaderArgs, "--input-type=module", "--eval", syntheticProbe + trailer],
        {
          encoding: "utf8",
          env: {
            ...process.env,
            ...env,
            TOKENLESS_HOOK_RUNNER: "",
            ANOLISA_ADAPTER_DIR: "",
            TOKENLESS_TEST_LOADER: syntheticLoader,
            TOKENLESS_TEST_LOADER_LOG: loaderLog,
            TOKENLESS_TEST_MOD_SOURCE: link,
            TOKENLESS_TEST_SYNTHETIC_PATH: evaluatedPath,
          },
        },
      );
      assert.equal(child.status, 0, child.stderr);
      const [runner = "", ...rest] = child.stdout.trim().split("\n");
      return { runner, servedUrl: readFileSync(loaderLog, "utf8").trim(), extra: rest.join("\n") };
    }

    // A custom PREFIX install, registered the way install.sh registers it.
    const prefixRoot = join(sandbox, "custom prefix", "share", "anolisa", "adapters", "tokenless");
    const prefixRunner = stageAdapterTree(prefixRoot);
    const prefixHome = join(sandbox, "prefix home");
    const prefixMods = join(prefixHome, ".commandcode", "mods");
    mkdirSync(prefixMods, { recursive: true });
    const prefixLink = join(prefixMods, "tokenless.ts");
    symlinkSync(join(prefixRoot, "cmd", "tokenless.ts"), prefixLink);

    const syntheticLoad = discoverEvaluatedAs(prefixLink, join(prefixMods, "tokenless.load-1.ts"), {
      HOME: prefixHome,
    });
    assert.equal(
      syntheticLoad.servedUrl,
      pathToFileURL(join(prefixMods, "tokenless.load-1.ts")).href,
      "the probe really evaluated the mod under the host's synthetic filename",
    );
    assert.equal(
      syntheticLoad.runner,
      prefixRunner,
      "a custom-PREFIX install keeps its own runner when the host evaluates the mod under a synthetic filename",
    );

    // The same registration read under its own path, which is the identity a
    // host gives the bytes when it evaluates the link in place instead of
    // renaming it. `import.meta.url` then names a file that exists, so
    // moduleDir() follows the symlink back into the adapter tree — the
    // discovery route the synthetic name above cannot take. Both shapes have to
    // agree, or the fix only moved the bug. The loader serves these bytes too:
    // cmd evaluates a mod's bytes rather than import()ing the link, and a bare
    // import of a `.ts` path is a node-22.6-only privilege CI does not have.
    const literal = discoverEvaluatedAs(prefixLink, prefixLink, { HOME: prefixHome });
    assert.equal(
      literal.servedUrl,
      pathToFileURL(prefixLink).href,
      "the probe really evaluated the mod under the registration's own path",
    );
    assert.equal(
      literal.runner,
      prefixRunner,
      "the registered link read under its own path resolves the same custom-PREFIX runner",
    );

    // A host that names the evaluated module after somewhere other than the
    // registration leaves no usable location in `import.meta.url` at all. What
    // cmd scans is what still ties those bytes to an install, so a second
    // prefix registered only through `mods.paths` — the documented way to
    // activate an installer override — must resolve to its own runner too.
    // `mods.paths` lists mod files: the host rejects a directory entry with
    // "configured mod path not found" and loads nothing, so the fixture writes
    // the file form and would not pass against a mod that expects directories.
    const listedRoot = join(sandbox, "listed prefix", "share", "anolisa", "adapters", "tokenless");
    const listedRunner = stageAdapterTree(listedRoot);
    const listedMods = join(sandbox, "listed mods");
    mkdirSync(listedMods, { recursive: true });
    const listedLink = join(listedMods, "tokenless.ts");
    symlinkSync(join(listedRoot, "cmd", "tokenless.ts"), listedLink);
    const listedHome = join(sandbox, "listed home");
    mkdirSync(join(listedHome, ".commandcode"), { recursive: true });
    writeFileSync(
      join(listedHome, ".commandcode", "settings.json"),
      `${JSON.stringify({ mods: { paths: [listedLink] } })}\n`,
    );
    const hostCache = join(sandbox, "host cache");
    mkdirSync(hostCache, { recursive: true });

    const listedLoad = discoverEvaluatedAs(listedLink, join(hostCache, "tokenless.load-1.ts"), {
      HOME: listedHome,
    });
    assert.equal(
      listedLoad.runner,
      listedRunner,
      "a mod registered through mods.paths resolves its own runner with no load-time path to follow",
    );

    // -- the runner stays bound to the install the host loaded ---------------
    // Two installs are registered at once and the loaded one has lost its
    // dispatcher. Borrowing the other tree's runner is not a harmless
    // fallback: that runner executes, and its replacement reaches the model.
    // The only correct outcomes are the loaded install's own runner or none.
    const ownedRoot = join(sandbox, "owned prefix", "share", "anolisa", "adapters", "tokenless");
    const ownedRunner = stageAdapterTree(ownedRoot);
    const otherRoot = join(sandbox, "other prefix", "share", "anolisa", "adapters", "tokenless");
    const otherRunner = stageAdapterTree(otherRoot);
    const splitHome = join(sandbox, "split home");
    const splitMods = join(splitHome, ".commandcode", "mods");
    mkdirSync(splitMods, { recursive: true });
    symlinkSync(join(ownedRoot, "cmd", "tokenless.ts"), join(splitMods, "tokenless.ts"));
    const looseMods = join(sandbox, "loose mods");
    mkdirSync(looseMods, { recursive: true });
    const looseLink = join(looseMods, "tokenless.ts");
    symlinkSync(join(otherRoot, "cmd", "tokenless.ts"), looseLink);
    writeFileSync(
      join(splitHome, ".commandcode", "settings.json"),
      `${JSON.stringify({ mods: { paths: [looseLink] } })}\n`,
    );
    renameSync(ownedRunner, `${ownedRunner}.aside`);

    const splitLoad = discoverEvaluatedAs(
      join(splitMods, "tokenless.ts"),
      join(splitMods, "tokenless.load-1.ts"),
      { HOME: splitHome },
      hookReplayTrailer,
    );
    assert.equal(
      splitLoad.runner,
      "null",
      `a registration whose own dispatcher is missing must not borrow another install's runner (got ${splitLoad.runner}, the other tree is ${otherRunner})`,
    );
    assert.deepEqual(
      JSON.parse(splitLoad.extra),
      { before: null, after: null },
      "with no dispatcher of its own both hooks leave the tool call and its result untouched",
    );
    renameSync(`${ownedRunner}.aside`, ownedRunner);

    // Restoring the dispatcher binds the same registration back to its own
    // tree, so the null above was the missing runner and not a broken lookup.
    const restoredLoad = discoverEvaluatedAs(
      join(splitMods, "tokenless.ts"),
      join(splitMods, "tokenless.load-1.ts"),
      { HOME: splitHome },
    );
    assert.equal(
      restoredLoad.runner,
      ownedRunner,
      "the loaded install's own dispatcher wins over the one mods.paths adds",
    );

    // -- a mod registered as the file shipped inside its own tree ------------
    // `mods.paths` takes a mod file, and the file an install ships is the one
    // already sitting in `<adapter>/cmd/`. Registering that directly is a
    // supported shape and leaves no link to follow, so ownership has to come
    // from the file the host actually loaded. Two complete installs are
    // registered below, the shipped file first and an installer link second,
    // and the host loads the first: its own runner has to win rather than the
    // next registration's.
    const shippedRoot = join(
      sandbox,
      "shipped prefix",
      "share",
      "anolisa",
      "adapters",
      "tokenless",
    );
    const shippedRunner = stageAdapterTree(shippedRoot);
    const shippedMod = join(shippedRoot, "cmd", "tokenless.ts");
    const shippedName = join(shippedRoot, "cmd", "tokenless.load-1.ts");
    const linkedRoot = join(sandbox, "linked prefix", "share", "anolisa", "adapters", "tokenless");
    const linkedRunner = stageAdapterTree(linkedRoot);
    const linkedMods = join(sandbox, "linked mods");
    mkdirSync(linkedMods, { recursive: true });
    const linkedLink = join(linkedMods, "tokenless.ts");
    symlinkSync(join(linkedRoot, "cmd", "tokenless.ts"), linkedLink);

    const directHome = join(sandbox, "direct home");
    const directSettings = join(directHome, ".commandcode", "settings.json");
    mkdirSync(join(directHome, ".commandcode", "mods"), { recursive: true });
    writeFileSync(
      directSettings,
      `${JSON.stringify({ mods: { paths: [shippedMod, linkedLink] } })}\n`,
    );

    const shippedLoad = discoverEvaluatedAs(shippedMod, shippedName, { HOME: directHome });
    assert.equal(
      shippedLoad.runner,
      shippedRunner,
      "a mod registered as the file shipped in its own tree binds to that tree, " +
        `not to the next registration (got ${shippedLoad.runner}, the other is ${linkedRunner})`,
    );

    // The same registration on its own. This is the case that resolved to
    // nothing at all before: a shipped file has no link to follow, so a lookup
    // that only accepts links reports no install and every hook is dropped.
    writeFileSync(directSettings, `${JSON.stringify({ mods: { paths: [shippedMod] } })}\n`);
    const onlyShipped = discoverEvaluatedAs(shippedMod, shippedName, { HOME: directHome });
    assert.equal(
      onlyShipped.runner,
      shippedRunner,
      "a shipped-file registration on its own still resolves its own runner",
    );

    // A hand-made copy in the mods directory has no adapter tree beside it, so
    // it identifies no install. The real registration still has to resolve the
    // runner instead of the copy binding the hooks to the mods directory.
    const copiedHome = join(sandbox, "copied home");
    const copiedMods = join(copiedHome, ".commandcode", "mods");
    mkdirSync(copiedMods, { recursive: true });
    copyFileSync(shippedMod, join(copiedMods, "tokenless.ts"));
    writeFileSync(
      join(copiedHome, ".commandcode", "settings.json"),
      `${JSON.stringify({ mods: { paths: [shippedMod] } })}\n`,
    );
    const copiedLoad = discoverEvaluatedAs(
      join(copiedMods, "tokenless.ts"),
      join(copiedMods, "tokenless.load-1.ts"),
      { HOME: copiedHome },
    );
    assert.equal(
      copiedLoad.runner,
      shippedRunner,
      "a plain copy in the mods directory is not an install, so the real registration resolves it",
    );
  }

  // -- beforeToolCall: RTK rewrite ------------------------------------------
  process.env.TOKENLESS_TEST_LOG = log;
  clearLog();
  const rewritten = await hooks.beforeToolCall({
    toolCallId: "call-1",
    toolName: "shell_command",
    input: { command: "git status", description: "check the tree", timeout: 30000 },
    state: { sessionId: "session-1" },
  });
  assert.equal(rewritten.input.command, "rtk git status");
  assert.equal(
    rewritten.input.description,
    "check the tree",
    "cmd replaces the input wholesale, so sibling fields must survive",
  );
  assert.equal(rewritten.input.timeout, 30000);
  assert.equal(rewritten.block, undefined, "a rewrite must not block the call");

  const calls = hookCalls();
  assert.deepEqual(
    calls.map((call) => call.hook),
    ["tool_ready_hook.sh", "rewrite_hook.py"],
    "readiness runs before the rewrite",
  );
  assert.ok(
    calls.every((call) => call.agent === "cmd"),
    "every hook invocation is attributed to agent=cmd",
  );
  assert.deepEqual(
    {
      session_id: calls[1].payload.session_id,
      tool_use_id: calls[1].payload.tool_use_id,
      tool_call_id: calls[1].payload.tool_call_id,
      tool_name: calls[1].payload.tool_name,
      tool_input: calls[1].payload.tool_input,
    },
    {
      session_id: "session-1",
      tool_use_id: "call-1",
      tool_call_id: "call-1",
      tool_name: "shell_command",
      tool_input: { command: "git status", description: "check the tree", timeout: 30000 },
    },
    "the protocol payload carries cmd's tool call identity",
  );

  // Windows' native shell tool takes the same rewrite path.
  clearLog();
  const powershell = await hooks.beforeToolCall({
    toolCallId: "call-ps",
    toolName: "powershell",
    input: { command: "git status" },
    state: { sessionId: "session-1" },
  });
  assert.equal(powershell.input.command, "rtk git status");

  // -- beforeToolCall: nothing to say ---------------------------------------
  clearLog();
  assert.equal(
    await hooks.beforeToolCall({
      toolCallId: "call-2",
      toolName: "read_file",
      input: { file_path: "/repo/README.md" },
      state: { sessionId: "session-1" },
    }),
    undefined,
    "a non-shell tool never reaches the rewrite hook",
  );
  assert.deepEqual(
    hookCalls().map((call) => call.hook),
    ["tool_ready_hook.sh"],
    "only readiness runs for a non-shell tool",
  );

  clearLog();
  process.env.TOKENLESS_TEST_REWRITE = "none";
  assert.equal(
    await hooks.beforeToolCall({
      toolCallId: "call-3",
      toolName: "shell_command",
      input: { command: "git status" },
      state: { sessionId: "session-1" },
    }),
    undefined,
    "a hook with no rewrite leaves the call alone",
  );
  process.env.TOKENLESS_TEST_REWRITE = "same";
  assert.equal(
    await hooks.beforeToolCall({
      toolCallId: "call-4",
      toolName: "shell_command",
      input: { command: "git status" },
      state: { sessionId: "session-1" },
    }),
    undefined,
    "an unchanged command is not reported as a rewrite",
  );
  delete process.env.TOKENLESS_TEST_REWRITE;

  // A shell tool without a command string (a background task id, say) is left
  // alone rather than rewritten into something cmd cannot run.
  clearLog();
  assert.equal(
    await hooks.beforeToolCall({
      toolCallId: "call-5",
      toolName: "shell_command",
      input: { run_in_background: true },
      state: { sessionId: "session-1" },
    }),
    undefined,
  );
  assert.deepEqual(
    hookCalls().map((call) => call.hook),
    ["tool_ready_hook.sh"],
  );

  // -- beforeToolCall: readiness --------------------------------------------
  process.env.TOKENLESS_TEST_READY = "block";
  const blocked = await hooks.beforeToolCall({
    toolCallId: "call-6",
    toolName: "shell_command",
    input: { command: "git status" },
    state: { sessionId: "session-1" },
  });
  assert.equal(blocked.block, true);
  assert.equal(blocked.additionalContext, "missing required dependency");
  assert.equal(blocked.input, undefined, "a blocked call carries no rewrite");

  process.env.TOKENLESS_TEST_READY = "block-noreason";
  const blockedSilently = await hooks.beforeToolCall({
    toolCallId: "call-7",
    toolName: "shell_command",
    input: { command: "git status" },
    state: { sessionId: "session-1" },
  });
  assert.equal(blockedSilently.block, true);
  assert.match(blockedSilently.additionalContext, /not ready/);

  process.env.TOKENLESS_TEST_READY = "partial";
  clearLog();
  const advised = await hooks.beforeToolCall({
    toolCallId: "call-8",
    toolName: "shell_command",
    input: { command: "git status" },
    state: { sessionId: "session-1" },
  });
  assert.equal(advised.additionalContext, "[tokenless:ready] partial");
  assert.equal(advised.input.command, "rtk git status", "advice and rewrite compose");
  delete process.env.TOKENLESS_TEST_READY;

  // -- afterToolCall: response compression ----------------------------------
  clearLog();
  const compressed = await hooks.afterToolCall({
    toolCallId: "call-9",
    toolName: "shell_command",
    input: { command: "cat build.log" },
    result: [{ type: "text", text: "original-response" }],
    isError: false,
    state: { sessionId: "session-1" },
  });
  assert.deepEqual(compressed.content, [
    { type: "text", text: "compressed-response" },
  ]);
  assert.equal(compressed.additionalContext, "[tokenless:env] warning");
  const [postCall] = hookCalls();
  assert.equal(postCall.hook, "compress_response_hook.py");
  assert.equal(postCall.agent, "cmd");
  assert.equal(
    postCall.payload.tool_response,
    "original-response",
    "Core measures the model-visible text, not the block envelope",
  );
  assert.equal(postCall.payload.is_error, undefined);

  // A plain-string result keeps its shape.
  const stringResult = await hooks.afterToolCall({
    toolCallId: "call-10",
    toolName: "web_fetch",
    input: {},
    result: "original-response",
    state: { sessionId: "session-1" },
  });
  assert.equal(stringResult.content, "compressed-response");

  // Non-text blocks keep their place; folded text lands in the first slot.
  const mixed = await hooks.afterToolCall({
    toolCallId: "call-11",
    toolName: "read_file",
    input: { file_path: "/repo/a.png" },
    result: [
      { type: "image", source: { data: "aaa" } },
      { type: "text", text: "first" },
      { type: "text", text: "second" },
    ],
    state: { sessionId: "session-1" },
  });
  assert.deepEqual(mixed.content, [
    { type: "image", source: { data: "aaa" } },
    { type: "text", text: "compressed-response" },
  ]);
  assert.deepEqual(
    mod.withReplacedText(
      [
        { type: "image", source: { data: "aaa" } },
        { type: "text", text: "first" },
        { type: "text", text: "second" },
      ],
      "compressed-response",
    ),
    [{ type: "image", source: { data: "aaa" } }, { type: "text", text: "compressed-response" }],
    "contiguous text blocks fold into the first slot",
  );

  // A non-text block *between* two text blocks is different: folding them into
  // one string would leave a single combined caption in front of both images,
  // so the model would lose the text-to-image pairing. Such a result stays
  // exactly as cmd produced it, and the hook is never called -- Core must not
  // record a saving for text the model still reads in full.
  clearLog();
  const interleaved = [
    { type: "text", text: "Image A:" },
    { type: "image", source: { data: "aaa" } },
    { type: "text", text: "Image B:" },
    { type: "image", source: { data: "bbb" } },
  ];
  assert.equal(
    await hooks.afterToolCall({
      toolCallId: "call-11b",
      toolName: "read_file",
      input: { file_path: "/repo/a.png" },
      result: interleaved,
      state: { sessionId: "session-1" },
    }),
    undefined,
    "an interleaved text/image result is left unchanged",
  );
  assert.equal(hookCalls().length, 0, "an interleaved result never reaches the hook");
  assert.equal(
    mod.withReplacedText(interleaved, "compressed-response"),
    null,
    "the rebuild helper refuses an interleaved result",
  );

  // One text block is nothing to interleave with, so it still compresses even
  // when an image follows it.
  clearLog();
  const singleText = await hooks.afterToolCall({
    toolCallId: "call-11c",
    toolName: "read_file",
    input: { file_path: "/repo/a.png" },
    result: [
      { type: "text", text: "Image A:" },
      { type: "image", source: { data: "aaa" } },
    ],
    state: { sessionId: "session-1" },
  });
  assert.deepEqual(singleText.content, [
    { type: "text", text: "compressed-response" },
    { type: "image", source: { data: "aaa" } },
  ]);

  // A failure keeps its diagnostic channel: the hook decides what to add.
  process.env.TOKENLESS_TEST_RESPONSE = "context";
  const failed = await hooks.afterToolCall({
    toolCallId: "call-12",
    toolName: "shell_command",
    input: { command: "missing-command" },
    result: [{ type: "text", text: "command not found" }],
    isError: true,
    state: { sessionId: "session-1" },
  });
  assert.equal(failed.content, undefined, "diagnostics-only replies replace nothing");
  assert.equal(failed.additionalContext, "[tokenless:env] warning");
  clearLog();
  await hooks.afterToolCall({
    toolCallId: "call-13",
    toolName: "shell_command",
    input: { command: "missing-command" },
    result: [{ type: "text", text: "command not found" }],
    isError: true,
    state: { sessionId: "session-1" },
  });
  assert.equal(
    hookCalls()[0].payload.is_error,
    true,
    "cmd's isError reaches the hook as is_error",
  );
  delete process.env.TOKENLESS_TEST_RESPONSE;

  // A result with no text is never sent anywhere.
  clearLog();
  assert.equal(
    await hooks.afterToolCall({
      toolCallId: "call-14",
      toolName: "read_file",
      input: {},
      result: [{ type: "image", source: { data: "aaa" } }],
      state: { sessionId: "session-1" },
    }),
    undefined,
  );
  assert.equal(
    await hooks.afterToolCall({
      toolCallId: "call-15",
      toolName: "read_file",
      input: {},
      result: null,
      state: { sessionId: "session-1" },
    }),
    undefined,
  );
  assert.deepEqual(hookCalls(), [], "a result with no text calls no hook");

  // -- session identity ------------------------------------------------------
  clearLog();
  const stateless = await hooks.afterToolCall({
    toolCallId: "call-16",
    toolName: "shell_command",
    input: { command: "true" },
    result: "text",
  });
  assert.ok(stateless, "a call without AgentState still compresses");
  const fallbackSession = hookCalls()[0].payload.session_id;
  assert.ok(fallbackSession, "the session id is never empty");
  clearLog();
  await hooks.afterToolCall({
    toolCallId: "call-17",
    toolName: "shell_command",
    input: { command: "true" },
    result: "text",
  });
  assert.equal(
    hookCalls()[0].payload.session_id,
    fallbackSession,
    "the pre/post pair must agree on the session that keys the RTK state",
  );

  // -- fail open ------------------------------------------------------------
  process.env.TOKENLESS_TEST_RESPONSE = "empty";
  assert.equal(
    await hooks.afterToolCall({
      toolCallId: "call-18",
      toolName: "shell_command",
      input: { command: "true" },
      result: "text",
      state: { sessionId: "session-1" },
    }),
    undefined,
    "an empty hook reply is no opinion",
  );
  delete process.env.TOKENLESS_TEST_RESPONSE;

  const noRunner = mod.createTokenlessHooks({ runner: null });
  assert.equal(
    await noRunner.beforeToolCall({
      toolCallId: "call-19",
      toolName: "shell_command",
      input: { command: "git status" },
      state: { sessionId: "session-1" },
    }),
    undefined,
    "no Tokenless install means no rewrite",
  );
  assert.equal(
    await noRunner.afterToolCall({
      toolCallId: "call-20",
      toolName: "shell_command",
      input: { command: "git status" },
      result: "text",
      state: { sessionId: "session-1" },
    }),
    undefined,
    "no Tokenless install means no compression",
  );

  const failingRunner = join(sandbox, "failing runner.sh");
  writeFileSync(failingRunner, "#!/usr/bin/env bash\ncat >/dev/null\nexit 3\n");
  const failing = mod.createTokenlessHooks({ runner: failingRunner });
  assert.equal(
    await failing.afterToolCall({
      toolCallId: "call-21",
      toolName: "shell_command",
      input: { command: "git status" },
      result: "text",
      state: { sessionId: "session-1" },
    }),
    undefined,
    "a failing hook leaves the result alone",
  );

  const garbageRunner = join(sandbox, "garbage runner.sh");
  writeFileSync(garbageRunner, "#!/usr/bin/env bash\ncat >/dev/null\necho 'not json'\n");
  const garbage = mod.createTokenlessHooks({ runner: garbageRunner });
  assert.equal(
    await garbage.beforeToolCall({
      toolCallId: "call-22",
      toolName: "shell_command",
      input: { command: "git status" },
      state: { sessionId: "session-1" },
    }),
    undefined,
    "an undecodable hook reply leaves the input alone",
  );

  // A hook that never returns must not pin the host: the timeout kills the
  // whole detached group and the call proceeds untouched.
  if (process.platform !== "win32") {
    const slowRunner = join(sandbox, "slow runner.sh");
    writeFileSync(
      slowRunner,
      "#!/usr/bin/env bash\ncat >/dev/null\nsleep 60 &\nsleeper=$!\nprintf '%s %s\\n' \"$$\" \"$sleeper\" > \"$TOKENLESS_TEST_PID\"\nsleep 60\n",
    );
    const pidFile = join(sandbox, "slow.pid");
    const probe = `
      import { copyFileSync } from "node:fs";
      copyFileSync(
        ${JSON.stringify(new URL("../adapters/tokenless/cmd/tokenless.ts", import.meta.url).pathname)},
        ${JSON.stringify(join(sandbox, "slow-probe.mjs"))},
      );
      const placed = await import(${JSON.stringify(pathToFileURL(join(sandbox, "slow-probe.mjs")).href)});
      const realSetTimeout = globalThis.setTimeout;
      globalThis.setTimeout = (callback, delay, ...args) =>
        realSetTimeout(callback, delay === 15_000 ? 500 : delay, ...args);
      const slow = placed.createTokenlessHooks({ runner: ${JSON.stringify(slowRunner)} });
      const out = await slow.afterToolCall({
        toolCallId: "call-slow", toolName: "shell_command",
        input: { command: "git status" }, result: "text", state: { sessionId: "s" },
      });
      console.log(JSON.stringify(out ?? null));
    `;
    const child = spawnSync(process.execPath, ["--input-type=module", "--eval", probe], {
      encoding: "utf8",
      env: { ...process.env, TOKENLESS_TEST_PID: pidFile },
      timeout: 10_000,
      killSignal: "SIGKILL",
    });
    assert.ifError(child.error);
    assert.equal(child.status, 0, child.stderr);
    assert.equal(child.stdout.trim(), "null", "a timed-out hook is no opinion");
    const pids = readFileSync(pidFile, "utf8").trim().split(/\s+/).map(Number);
    const deadline = Date.now() + 2_000;
    let live = [];
    do {
      live = pids.filter((pid) => {
        try {
          process.kill(pid, 0);
          return true;
        } catch {
          return false;
        }
      });
      if (!live.length) break;
      await new Promise((resolve) => setTimeout(resolve, 20));
    } while (Date.now() < deadline);
    for (const pid of live) {
      try {
        process.kill(pid, "SIGKILL");
      } catch {}
    }
    assert.deepEqual(live, [], "the timed-out hook process group survived cleanup");
  }

  console.log("Command Code mod tests passed");
} finally {
  rmSync(sandbox, { recursive: true, force: true });
}
