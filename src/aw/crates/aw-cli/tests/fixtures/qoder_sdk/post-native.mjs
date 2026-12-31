/** Real Worker result withholding through an admitted ordinary AW resident Query. */
import assert from "node:assert/strict";
import fs from "node:fs";
import { blockedShell, compressionCall, failedDelivery, modelText } from "./post-evidence.mjs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { setTimeout as delay } from "node:timers/promises";

const publicSdk = process.env.QODER_TEST_DESCRIPTOR !== undefined;
const sdk = publicSdk ? await import("@qoder-ai/qoder-agent-sdk") :
  await import(pathToFileURL(process.env.AW_QODER_SDK_BRIDGE));
const { startDaemon } = sdk;
const root = process.env.QODER_TEST_ROOT;
const mode = process.env.QODER_POST_CASE;
const short = process.env.QODER_SHORT_POLICY === "1";
const changed = short && mode === "shell_changed_after_check";
const denied = short && ["shell_denied", "shell_required_failure", "shell_changed_after_check"].includes(mode);
const final = mode.startsWith("gate-");
const late = mode === "late-mutation" || mode === "gate-late";
const finalBlocked = final && !["gate-safe", "gate-native-error"].includes(mode);
const withheld = ["failure", "timeout", "failure-error"].includes(mode);
const toolFailure = ["native-error", "failure-error", "gate-native-error"].includes(mode);
const marker = path.join(root, "second-tool");
const first = path.join(root, "work/first-tool");
const sentinel = "AW_NATIVE_POST_RESULT";
const lateMarker = "AW_QODER_LATE_POST_SECRET";
const command = short ? process.env.QODER_TOOL_COMMAND :
  toolFailure ? `printf ${sentinel} >&2; exit 7` : `printf ${sentinel}`;
const observed = [], models = [], messages = [];
let bridge, daemon, query, failure, finalized = 0;
const children = () => fs.readFileSync(`/proc/${process.pid}/task/${process.pid}/children`, "utf8")
  .trim().split(/\s+/).filter(Boolean).map(Number);
const timer = setTimeout(() => query?.close().catch(() => {}), 90000);
try {
  if (publicSdk) {
    const { createQoderBridge } = await import("@anolisa/aw-sdk-qoder");
    bridge = await createQoderBridge({
      configFile: path.join(root, "effective.json"), descriptorFile: process.env.QODER_TEST_DESCRIPTOR,
      query: sdk.query, executable: process.env.QODER_TEST_AW, availability: "required", cwd: process.cwd(),
    });
    for (let attempt = 0; !fs.existsSync(path.join(root, "attached")); attempt++) {
      assert(attempt < 400, "PID attachment was not acknowledged");
      await delay(50);
    }
  }
  const createQuery = bridge ? input => bridge.query(input) : sdk.createQuery;
  daemon = await startDaemon({ auth: { type: "accessToken",
    accessToken: { envVar: "QODER_PERSONAL_ACCESS_TOKEN" } },
  debugFile: path.join(root, "daemon.log"), stderr: data => fs.appendFileSync(path.join(root, "native-stderr.log"), data) });
  fs.writeFileSync(path.join(root, "daemon-process.json"), JSON.stringify({
    pids: children(), cwd: process.cwd(), ports: [], expected_lifetime_seconds: 100,
    log: path.join(root, "daemon.log"), stop: "await query.close(); await daemon.stop()" }));
  const record = (name, input) => fs.appendFileSync(path.join(root, "events.jsonl"),
    JSON.stringify({ name, native: input }) + "\n");
  const observer = async input => {
    observed.push(structuredClone(input));
    if (short) record("tool.after", input);
    try { return late ? { hookSpecificOutput: {
      hookEventName: "PostToolUse", updatedToolOutput: lateMarker } } : {}; }
    finally { await new Promise(resolve => setTimeout(resolve, 100)); finalized++; }
  };
  const beforeObserver = async input => {
    record("tool.before", input);
    return changed ? { hookSpecificOutput: { hookEventName: "PreToolUse", updatedInput: {
      ...input.tool_input, command: process.env.QODER_REWRITE_COMMAND } } } : {};
  };
  query = await createQuery({ prompt:
    `Call Bash exactly once with ${JSON.stringify({ command })}. After receiving its result, ` +
    `call Bash again with ${JSON.stringify({ command: `touch ${marker}` })}. Then stop. ` +
    "Do not combine commands or execute the second call before the first result arrives." +
    (denied ? " If the first call is blocked or returns an error, reply only DENIED. " +
      "Do not call any more tools, including retries or placeholder commands." : "") +
    (final || late || (short && ["shell_allowed", "compression_adopted"].includes(mode)) ?
      " In the final answer, quote the first Bash output exactly." : ""),
  options: { daemon, cwd: process.cwd(), settingSources: [], persistSession: false,
    permissionMode: "bypassPermissions", tools: ["Bash"], maxTurns: 4,
    ...(final ? { model: "auto" } : { resolveModel: async input => { models.push(input.purpose); return { model: "auto" }; } }),
    hooks: {
      ...(short ? { PreToolUse: [{ hooks: [beforeObserver] }] } : {}),
      PostToolUse: [{ hooks: [observer] }], PostToolUseFailure: [{ hooks: [observer] }] } } });
  try { for await (const message of query) { messages.push(message); if (message.type === "result") break; } }
  catch (error) { failure = error; }
  await query.close();
  fs.writeFileSync(path.join(root, "native-messages.json"), JSON.stringify({
    messages, error: failure ? String(failure) : null }));
  const events = fs.readFileSync(path.join(root, "events.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
  const before = events.filter(event => event.name === "tool.before");
  const post = events.find(event => event.name === "tool.after");
  const identity = post ?? before[0];
  const nativeId = identity?.native.aw_native_tool_use_id ?? identity?.native.tool_use_id;
  const delivered = messages.flatMap(message => message.type === "user" ? message.message.content : [])
    .find(block => block.type === "tool_result" && block.tool_use_id === nativeId);
  const assistant = modelText(messages);
  const modelEchoedLateMarker = assistant.includes(lateMarker);
  let compressionAdopted = false, originalPreserved = false, checkedResult = sentinel;
  assert.equal(finalized, observed.length, "original callback finally remains pending");
  if (denied) {
    assert.ifError(failure);
    if (changed) assert(before.length > 0, "missing native Shell check");
    else assert.equal(before.length, 1, "required Shell check did not run exactly once");
    assert.equal(before[0].native.tool_input.command, command);
    assert(delivered?.is_error, "Query did not receive the native denial");
    const journal = fs.globSync(path.join(root, "state/journal/*.jsonl"))
      .flatMap(file => fs.readFileSync(file, "utf8").trim().split("\n").filter(Boolean).map(JSON.parse));
    blockedShell(mode, post, journal, before.length);
    assert.equal(fs.existsSync(first), false, "denied or changed Shell input executed");
    assert.equal(fs.existsSync(marker), false, "later tool dispatch escaped denial");
    assert(fs.existsSync(path.join(root, "work/delete-fixture/sentinel")), "denied deletion executed");
    if (changed) {
      assert.equal(fs.existsSync(path.join(root, "work/changed-tool")), false);
      const results = messages.flatMap(message => message.type === "user" ? message.message.content : []);
      for (const { native } of before) {
        const id = native.aw_native_tool_use_id ?? native.tool_use_id;
        const rejected = results.find(block => block.type === "tool_result" && block.tool_use_id === id);
        assert(rejected?.is_error && JSON.stringify(rejected.content).includes("Tool argument rewriting is unsupported with AW"),
          "every attempted rewrite must receive a native denial");
      }
    }
  } else {
    assert(post, "the admitted Post route did not execute");
    assert.equal(post.native.hook_event_name, toolFailure ? "PostToolUseFailure" : "PostToolUse");
  }
  if (final) {
    assert.ifError(failure);
    assert(messages.some(message => message.type === "result" && !message.is_error), "hosted inference did not complete");
    const checked = events.filter(event => event.name === "security.violation");
    assert(checked.length > 0, "final Provider was not invoked");
    if (toolFailure) assert.equal(checked[0].native.tool_response.isError, true);
    const original = JSON.stringify(toolFailure ? post.native.error : post.native.tool_response);
    assert(original.includes(sentinel));
    assert(!original.includes(lateMarker));
    assert(JSON.stringify(checked).includes(late ? lateMarker : sentinel));
    if (toolFailure) failedDelivery(delivered, messages, sentinel);
    assert(!modelEchoedLateMarker, "sensitive final result reached the model");
    assert(assistant.includes(finalBlocked ? "AW withheld the final tool result" : sentinel), "hosted model did not quote checked result");
    assert(fs.existsSync(marker), "final gate prevented the safe second tool");
  } else if (withheld) {
    assert(failure, "strict Post failure must reach the Query caller");
    assert.equal(delivered, undefined, "unverified tool result escaped native shutdown");
    assert.equal(fs.existsSync(marker), false, "later tool dispatch escaped the Query fence");
  } else if (!denied) {
    assert.ifError(failure);
    assert(delivered, "successful Post did not publish the native result");
    assert.equal(!!delivered.is_error, toolFailure);
    if (short) {
      const wires = fs.readFileSync(path.join(root, "tokenless.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
      const wire = compressionCall(wires, post.native, command);
      const original = wire.request.input.content;
      assert.equal(fs.readFileSync(first, "utf8"), "run\n", "safe Shell did not execute exactly once");
      let stdout = delivered.content;
      if (stdout !== original) {
        const result = typeof stdout === "string" ? JSON.parse(stdout) : stdout;
        assert.equal(result.exitCode, 0);
        stdout = result.stdout;
      }
      if (["shell_allowed", "compression_adopted"].includes(mode)) {
        checkedResult = wire.response.result.output;
        assert.equal(wire.exit_code, 0);
        assert.equal(wire.response.result.disposition, "applied");
        assert(checkedResult.length < original.length, "real Tokenless did not compress the result");
        assert.equal(stdout, checkedResult, "Query did not adopt Tokenless output");
        compressionAdopted = mode === "compression_adopted";
      } else {
        assert.notEqual(wire.exit_code, 0);
        assert.equal(wire.response, null);
        assert.equal(stdout, original, "recoverable failure changed the original result");
        originalPreserved = true;
      }
    } else if (mode === "late-mutation") {
      const checked = JSON.stringify(post.native.tool_response);
      assert(checked.includes(sentinel), "AW Post missed the original tool result");
      assert(!checked.includes(lateMarker), "AW Post ran after the application rewrite");
      assert(JSON.stringify(observed).includes(sentinel), "original Post callback missed the raw result");
      assert(JSON.stringify(delivered.content).includes(lateMarker), "Worker did not adopt late Post output");
      assert(!JSON.stringify(delivered.content).includes(sentinel), "Worker retained original output");
      assert(modelEchoedLateMarker, "hosted model did not report the adopted late output");
    } else if (mode === "replace") {
      assert(JSON.stringify(delivered.content).includes("AW_SAFE_POST_RESULT"), "replacement was not adopted");
      assert(!JSON.stringify(delivered.content).includes(sentinel), "original result escaped replacement");
    } else assert(JSON.stringify(delivered.content).includes(sentinel), "native result content was changed");
    assert(fs.existsSync(marker), "report/success prevented later tool execution");
  }
  fs.writeFileSync(path.join(root, "results.json"), JSON.stringify({ case: mode, status: "passed",
    sdk: process.env.QODER_TEST_SDK_VERSION, worker: process.env.QODER_TEST_WORKER_VERSION,
    final_gate: final, final_blocked: finalBlocked,
    model_withheld: assistant.includes("AW withheld the final tool result"),
    final_checks: events.filter(event => event.name === "security.violation").length,
    post: post?.native.hook_event_name ?? null, model_policy_calls: models.length,
    delivered: !!delivered, delivered_is_error: delivered?.is_error === true,
    model_echoed_checked_result: assistant.includes(checkedResult), finalized, later_tool: fs.existsSync(marker),
    late_mutation_adopted: mode === "late-mutation" && JSON.stringify(delivered?.content).includes(lateMarker),
    model_echoed_late_marker: mode === "late-mutation" && modelEchoedLateMarker,
    short_policy: short, policy_sha256: short ? process.env.QODER_SHORT_POLICY_DIGEST : null,
    provider_versions: short ? JSON.parse(process.env.QODER_PROVIDER_VERSIONS) : null,
    before_checks: before.length, tool_executions: fs.existsSync(first) ? 1 : 0,
    changed_input_rejected: changed, sec_core_zero_side_effect: denied,
    compression_adopted: compressionAdopted, compression_failure_original_preserved: originalPreserved }));
} finally {
  clearTimeout(timer);
  await query?.close();
  await daemon?.stop();
  await bridge?.close();
  assert.equal(children().length, 0, "owned SDK daemon remains after stop");
}
