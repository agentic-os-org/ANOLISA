import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { createRequire } from "node:module";
import { appFixture, field, hook, installProfile, profile, target } from "./profile-fixture.mjs";
import { spawnSync } from "node:child_process";
import { LanguageSource, sourceCapabilities } from "../src/sources.mjs";
import test from "node:test";
import { mkdtemp, rm } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import {
  AwError,
  Instance,
  SingleUseAcpOptions,
  resolveAcpPermissionResponse,
  toAcpPermissionRequest,
} from "../src/client.mjs";
import { readProviderLog, startAwService, BINARY } from "./source-mutation-fixture.mjs";

import { checkedReplacement } from "../src/source-helpers.mjs";

test("raw snapshots require unique decoded names within each object", () => {
  const duplicates = [
    '{"label":"safe","label":"other"}',
    '{"label":"a","\\u006cabel":"b"}',
    '{"rows":[{"inner":{"__proto__":1,"__proto__":2}}]}',
    '[{"\\ud83d\\ude00":true,"😀":false}]',
  ];
  const valid = '{"label":"{ \\"label\\": 1 }","rows":[{"label":1},{"label":2}]}';
  for (const stringBinding of [false, true]) {
    for (const raw of duplicates) {
      assert.throws(() => checkedReplacement(raw, JSON.parse(raw), stringBinding),
        { code: "source_input_duplicate_key" });
    }
    checkedReplacement(valid, JSON.parse(valid), stringBinding);
  }
});

const acpOptions = [
  { optionId: "yes", name: "Allow", kind: "allow_once" },
  { optionId: "no", name: "Reject", kind: "reject_once" },
];
const invalidPermission = (error) =>
  error instanceof AwError && error.code === "invalid_acp_permission";

test("ACP responses require an AW request ID", () => {
  const response = { outcome: { outcome: "cancelled" } };
  for (const id of ["", " ", "a b", "a\n", "a\x7f", "é", "x".repeat(129), 1, null]) {
    assert.throws(
      () => resolveAcpPermissionResponse(id, acpOptions, response),
      invalidPermission,
    );
  }
  for (const requestId of ["req-1", "!", "~".repeat(128)]) {
    assert.deepEqual(resolveAcpPermissionResponse(requestId, acpOptions, response), {
      version: "aw-approval/v1alpha1",
      requestId,
      decision: "cancelled",
    });
  }
});

test("ACP rejects malformed option lists with a typed error", () => {
  const response = { outcome: { outcome: "cancelled" } };
  for (const options of [
    null, undefined, 123, "ab", {}, [], [acpOptions[0]], [...acpOptions, acpOptions[0]],
  ]) {
    assert.throws(() => SingleUseAcpOptions.fromNative(options), invalidPermission);
    assert.throws(
      () => resolveAcpPermissionResponse("req-1", options, response),
      invalidPermission,
    );
  }
  const persistent = { optionId: "keep", name: "Always", kind: "allow_always" };
  assert.throws(
    () => resolveAcpPermissionResponse("req-1", [...acpOptions, persistent], response),
    invalidPermission,
  );
});

test("ACP requires objects for the response and its outcome", () => {
  for (const response of [
    null, undefined, "cancelled", [],
    Object.assign([], { outcome: { outcome: "cancelled" } }),
    { outcome: null },
    { outcome: "cancelled" },
    { outcome: [] },
    { outcome: Object.assign([], { outcome: "cancelled" }) },
  ]) {
    assert.throws(
      () => resolveAcpPermissionResponse("req-1", acpOptions, response),
      invalidPermission,
    );
  }
});

test("ACP v1 preserves exact numbers and withholds persistent options", () => {
  const snapshot = '{"n":9007199254740993,"f":1.0000000000000001}';
  const { toolCall, options } = toAcpPermissionRequest({
    sessionId: "s",
    toolCall: {
      toolCallId: "c",
      name: "read",
      cwd: null,
      rawInputJson: snapshot,
      requestedPermissions: { 2: ["read"], 10: ["write"] },
    },
  });
  assert.equal(JSON.stringify(toolCall.rawInput), snapshot);
  assert.ok(
    toolCall.content[0].content.text.indexOf('"10"') <
      toolCall.content[0].content.text.indexOf('"2"'),
  );
  assert.ok(
    sourceCapabilities(undefined, { onApprovalRequested() {} }).events[
      "permission.request"
    ].includes("ask"),
  );
  assert.ok(!sourceCapabilities().events["permission.request"]);
  assert.ok(toolCall.content[0].content.text.endsWith(snapshot));
  const native = SingleUseAcpOptions.fromNative([
    ...options,
    { optionId: "keep", name: "Always", kind: "allow_always" },
  ]);
  assert.equal(
    resolveAcpPermissionResponse("r", options, native.response("reject_once"))
      .decision,
    "reject_once",
  );
  assert.throws(() =>
    resolveAcpPermissionResponse("r", options, {
      outcome: { outcome: "selected", optionId: "keep" },
    }),
  );
});

test("ACP approval scope preserves nested permissions and avoids prototype leakage", () => {
  const perms = Object.create(null);
  perms.__proto__ = { polluted: true };
  perms.filesystem = {
    roots: [{ path: "/tmp/work", writable: true }],
    mode: "read-write",
  };
  const acp = toAcpPermissionRequest({
    sessionId: "sess-nested",
    reasonCode: "policy_ask",
    reason: "needs review",
    toolCall: {
      toolCallId: "call-nested",
      name: "bash",
      nativeName: "Bash",
      cwd: "/tmp/work",
      requestedPermissions: perms,
      rawInputJson: '{"command":"ls"}',
    },
  });
  const text = acp.toolCall.content[0].content.text;
  const scopeJson = text
    .slice("Approval scope\n".length)
    .split("\n\nTool input (JSON)\n")[0];
  assert.equal(
    scopeJson,
    [
      "{",
      '  "cwd": "/tmp/work",',
      '  "nativeName": "Bash",',
      '  "reason": "needs review",',
      '  "reasonCode": "policy_ask",',
      '  "requestedPermissions": {',
      '    "__proto__": {',
      '      "polluted": true',
      "    },",
      '    "filesystem": {',
      '      "mode": "read-write",',
      '      "roots": [',
      "        {",
      '          "path": "/tmp/work",',
      '          "writable": true',
      "        }",
      "      ]",
      "    }",
      "  }",
      "}",
    ].join("\n"),
  );

  // Sparse arrays must serialize holes as null (matching JSON.stringify).
  const sparse = new Array(3);
  sparse[1] = { z: 1, a: 2 };
  const sparseAcp = toAcpPermissionRequest({
    sessionId: "sess-sparse",
    toolCall: {
      toolCallId: "call-sparse",
      name: "bash",
      cwd: null,
      requestedPermissions: { holes: new Array(3), mixed: sparse },
      rawInputJson: "{}",
    },
  });
  const sparseJson = sparseAcp.toolCall.content[0].content.text
    .slice("Approval scope\n".length)
    .split("\n\nTool input (JSON)\n")[0];
  assert.deepEqual(JSON.parse(sparseJson), {
    cwd: null,
    requestedPermissions: {
      holes: [null, null, null],
      mixed: [null, { a: 2, z: 1 }, null],
    },
  });
});

test("ACP option and response validation rejects array options and inherited fields", () => {
  const options = [
    { optionId: "allow", kind: "allow_once", name: "Allow once" },
    { optionId: "reject", kind: "reject_once", name: "Reject once" },
  ];
  const inheritedOption = Object.create(options[0]);
  const arrayOption = Object.assign([], options[0]);
  for (const badList of [
    [inheritedOption, options[1]],
    [arrayOption, options[1]],
  ]) {
    assert.throws(() => SingleUseAcpOptions.fromNative(badList), {
      code: "invalid_acp_permission",
    });
  }
  const inheritedResponse = Object.create({
    outcome: { outcome: "cancelled" },
  });
  const inheritedBody = {
    outcome: Object.create({ outcome: "cancelled" }),
  };
  for (const badResponse of [inheritedResponse, inheritedBody]) {
    assert.throws(
      () => resolveAcpPermissionResponse("req-1", options, badResponse),
      { code: "invalid_acp_permission" },
    );
  }
});

test(
  "approval resumes the held rewrite and aborts a withdrawn native prompt",
  { skip: !BINARY, timeout: 15000 },
  async () => {
    const dir = await mkdtemp("/tmp/aw-approval-");
    const service = await startAwService(dir, { approvals: true });
    let shown = Promise.withResolvers(),
      aborted = Promise.withResolvers();
    const approved = [], snapshots = [];
    const instance = new Instance({
      endpoint: service.endpoint,
      target: "app",
      availability: "required",
      // Registration probes a real Provider process before the approval scenario starts.
      timeoutMs: 5000,
      install: () => true,
      capabilities: {
        adapter: "sdk",
        entrypoint: "application",
        version: "aw-hook-source/v1",
        post_permission: true,
        events: {
          "tool.before": ["block", "replace_input"],
          "permission.request": ["block"],
        },
      },
      onApprovalRequested: async (request, signal) => {
        if (["abort", "shutdown"].includes(request.sessionId)) {
          shown.resolve();
          signal.addEventListener("abort", aborted.resolve, { once: true });
          await aborted.promise;
          return "cancelled";
        }
        snapshots.push(request.toolCall.rawInputJson);
        assert.equal(request.toolCall.nativeName ?? request.toolCall.name, "Shell");
        if (request.event === "tool.before") {
          approved.push(JSON.parse(request.toolCall.rawInputJson).command);
          if (request.sessionId === "s") await delay(1100);
        }
        return "allow_once";
      },
    });
    try {
      await instance.connect();
      const task = await instance.task();
      const payload = {
        name: "Shell",
        call_id: "c",
        session_id: "s",
        input: { command: "raw:date" },
      };
      const executed = [], nativeChecks = [];
      function nativePermission(heldInput) {
        nativeChecks.push(heldInput.command);
        return heldInput.command !== "raw:veto";
      }
      async function dispatch(call) {
        const original = call.input.command;
        const result = await task.emit("tool.before", call);
        assert.equal(result.decision, "continue");
        assert.equal(result.updated_input.command, original.replace("raw:", "safe:"));
        if (!nativePermission(call.input)) return "native_veto";
        executed.push(result.updated_input.command);
        return "executed";
      }
      assert.equal(await dispatch(payload), "executed");
      assert.equal(await dispatch({ ...payload, session_id: "veto", input: { command: "raw:veto" } }), "native_veto");
      assert.deepEqual(approved, ["raw:date", "raw:veto"]);
      assert.deepEqual(nativeChecks, approved);
      assert.deepEqual(executed, ["safe:date"]);
      assert.equal(
        (await task.emit("permission.request", payload)).decision,
        "continue",
      );
      assert.deepEqual(await task.emit("permission.request", { ...payload, name: "Read" }),
        { decision: "continue", coverage: "not_configured" });
      await assert.rejects(task.emit("permission.request", { ...payload, input: { n: 2 ** 53 } }),
        { code: "approval_input_not_lossless" });
      for (const [index, names] of [{}, { native_name: null }, { name: "Read", native_name: "Shell" }].entries()) {
        assert.deepEqual(await task.emit("permission.request", { ...payload, session_id: `selector-${index}`, ...names }),
          { decision: "continue", coverage: "checked" });
      }
      assert.deepEqual(await task.emit("permission.request", { ...payload, native_name: "Read" }),
        { decision: "continue", coverage: "not_configured" });
      const raw = '{ "values": [-0, 1.0, 1e2, 1000.5, true] }';
      assert.deepEqual(await task.emit("permission.request", { ...payload, session_id: "values", raw_input_json: raw,
        input: { values: [0, 1, 100, 1000.5, true] } }), { decision: "continue", coverage: "checked" });
      assert.equal(snapshots.at(-1), raw);
      const beforeRaw = '{ "command":"raw:date", "values":[-0,1.0,1e2] }';
      const before = await task.emit("tool.before", { ...payload, session_id: "provider-values",
        raw_input_json: beforeRaw, input: { command: "raw:date", values: [0, 1, 100] } });
      assert.equal(before.decision, "continue");
      assert.equal(snapshots.at(-1), beforeRaw);
      const presented = snapshots.length;
      for (const [token, projected] of [["true", 1], ["1.0000000000000001", 1],
        ["9007199254740993", 9007199254740992], ["1e-400", 0]]) {
        await assert.rejects(task.emit("permission.request", { ...payload, session_id: "loss-" + token, input: { values: [projected] },
          raw_input_json: `{"values":[${token}]}` }),
          { code: token === "true" ? "approval_snapshot_changed" : "approval_input_mismatch" });
      }
      assert.equal(snapshots.length, presented);
      const controller = new AbortController();
      const waiting = task.emit(
        "permission.request",
        { ...payload, session_id: "abort" },
        controller.signal,
      );
      await shown.promise;
      controller.abort();
      await assert.rejects(waiting);
      await aborted.promise;
      shown = Promise.withResolvers();
      aborted = Promise.withResolvers();
      const closing = task
        .emit("permission.request", { ...payload, session_id: "shutdown" })
        .then(
          (result) => result.decision,
          () => "closed",
        );
      await shown.promise;
      await instance.close();
      await aborted.promise;
      assert.ok(["closed", "block"].includes(await closing));
    } finally {
      try {
        await instance.close();
      } finally {
        await service.stop();
        await rm(dir, { recursive: true });
      }
    }
  },
);

test("observe-only json_string sends decimals to the Provider and the native tool", { skip: !BINARY }, async (t) => {
  const { root, entry } = appFixture(t, { "main.cjs":
    "exports.calls = []; exports.run = async input => { exports.calls.push(input); return input; };" });
  const service = await startAwService(root, { observeOnly: true });
  t.after(() => service.stop());
  const source = await installProfile(t, profile([target("run", { call: "async",
    hooks: { "tool.before": hook([], ["report"]) },
    fields: { tool_name: { const: "Shell" }, input: field("arg.0", "json_string") },
  })]), { resolveFrom: entry });
  try {
    await source.activate({ endpoint: service.endpoint, target: "app" });
    const sdk = createRequire(entry)("profile-fixture");
    const inputs = ['{"value":0.5}', '{"value":0.1,"nested":[-0,1.0,1e2]}'];
    for (const raw of inputs) assert.equal(await sdk.run(raw), raw);
    assert.deepEqual(sdk.calls, inputs);
    assert.deepEqual(readProviderLog(service.logPath).map(row => row.input),
      [{ value: 0.5 }, { value: 0.1, nested: [0, 1, 100] }]);
  } finally { await source.teardown(); }
});

for (const codec of ["json", "json_string"]) {
  test(`profile adopts exact Provider numbers with a ${codec} binding`, { skip: !BINARY }, async (t) => {
    const { root, entry } = appFixture(t, { "main.cjs":
      "exports.calls = []; exports.run = async function(input) { exports.calls.push(input); return input; };" });
    const service = await startAwService(root, { approvals: true, logicalRewrite: true });
    t.after(() => service.stop());
    const file = join(root, "provider.py");
    const script = readFileSync(file, "utf8")
      .replace("inp['command'] = 'safe:' + cmd[4:]", "inp.update(command='safe:'+cmd[4:], generated=9007199254740993, extra='lossy' if cmd == 'raw:round' else 3.25)")
      .replace("print(json.dumps(out))", `print(json.dumps(out).replace('"lossy"', '3.0000000000000001'))`);
    writeFileSync(file, script);
    const source = await installProfile(t, profile([target("run", { call: "async",
      hooks: { "tool.before": hook(["block", "ask", "replace_input"], ["report", "block"]),
        "permission.request": hook(["block", "ask"], ["report", "block"]) },
      fields: { tool_name: { const: "Shell" }, input: field("arg.0", codec) },
    })]), { resolveFrom: entry });
    const seen = [];
    try {
      await source.activate({ endpoint: service.endpoint, target: "app", onApprovalRequested(request) {
        seen.push(request.toolCall.rawInputJson);
        return "allow_once";
      } });
      const targetModule = createRequire(entry)("profile-fixture");
      if (codec === "json") {
        await assert.rejects(targetModule.run({ command: "raw:id" }), { code: "source_input_not_lossless" });
        assert.deepEqual(targetModule.calls, []);
      } else {
        for (const fraction of ["0.1", "1.0000000000000001"]) {
          await assert.rejects(targetModule.run(`{"command":"raw:id","fraction":${fraction}}`),
            { code: "approval_input_mismatch" });
        }
        assert.deepEqual(targetModule.calls, []);
        assert.deepEqual(seen, []);
        const raw = '{"command":"raw:id","id":9007199254740993,"fraction":1000.5,"values":[-0,1.0,1e2]}';
        const output = await targetModule.run(raw);
        assert.deepEqual(seen, [raw, output]);
        assert.match(output, /"command":\s*"safe:id"/);
        assert.match(output, /"id":\s*9007199254740993\b/);
        assert.match(output, /"generated":\s*9007199254740993\b/);
        assert.match(output, /"fraction":\s*1000\.5\b/);
        assert.match(output, /"extra":\s*3\.25\b/);
        const round = '{"command":"raw:round"}';
        await assert.rejects(targetModule.run(round), { code: "approval_input_mismatch" });
        assert.deepEqual(seen, [raw, output, round]);
        assert.deepEqual(targetModule.calls, [output]);
      }
    } finally { await source.teardown(); }
  });
}

test("generic profile refuses a terminal rewrite after approval at registration", { skip: !BINARY }, async (t) => {
  const { root, entry } = appFixture(t, { "main.cjs": "exports.run = async x => x;" });
  const service = await startAwService(root, { approvals: true });
  t.after(() => service.stop());
  const source = await installProfile(t, profile([target("run", {
    call: "async",
    hooks: { "tool.before": hook(["block", "ask", "replace_input"], ["report", "block"]),
      "permission.request": hook(["block", "ask"], ["report", "block"]) },
    fields: { tool_name: { const: "Shell" }, input: field("arg.0", "json_string") },
  })]), { resolveFrom: entry });
  try {
    await assert.rejects(source.activate({
      endpoint: service.endpoint, target: "app", onApprovalRequested: () => "allow_once",
    }), { code: "binding_preflight" });
  } finally { await source.teardown(); }
});

test("application policy updates require opt-in and a released session",
  { skip: !BINARY, timeout: 20000 }, async (t) => {
    const dir = await mkdtemp("/tmp/aw-reload-");
    const service = await startAwService(dir, { observeOnly: true });
    t.after(async () => {
      await service.stop();
      await rm(dir, { recursive: true, force: true });
    });
    const options = { endpoint: join(dir, "s", "io.sock"), target: "app" };
    const policy = join(dir, "aw.json");
    const candidate = JSON.parse(readFileSync(policy, "utf8"));
    candidate.spec.events = {};
    writeFileSync(policy, JSON.stringify(candidate));
    const update = () => spawnSync(BINARY, [
      "update", "--socket", service.endpoint, "--agent", "app", "--policy", policy,
    ], { encoding: "utf8", timeout: 5000 });
    const fixed = LanguageSource.create(options);
    try {
      await fixed.connect();
      assert.match(update().stderr, /unsupported/);
    } finally {
      await fixed.close();
    }
    const source = LanguageSource.create({ ...options, reloadable: true });
    try {
      await source.connect();
      await assert.rejects(
        source.withSession({ events: ["tool.after"] }, () => assert.fail("unexpected entry")),
        { code: "source_route_coverage_incomplete" },
      );
      await source.withSession({ sessionId: "active" }, async (session) => {
        assert.match(update().stderr, /busy/);
        const result = await session.beforeTool("read", {});
        assert.equal(result.decision.coverage, "checked");
        assert.match(update().stderr, /busy/);
      });
      const applied = update();
      assert.equal(applied.status, 0, applied.stderr);
      assert.equal(readProviderLog(service.logPath).length, 1);
      await source.withSession({ sessionId: "next" }, async (session) => {
        const result = await session.beforeTool("read", {});
        assert.equal(result.decision.decision, "continue");
        assert.equal(readProviderLog(service.logPath).length, 1);
      });
    } finally {
      await source.close();
    }
  });
