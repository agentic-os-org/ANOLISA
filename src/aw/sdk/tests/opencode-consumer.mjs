import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { once } from "node:events";
import { setTimeout as delay } from "node:timers/promises";
import plugin from "./opencode.mjs";

const waits = new Map();
const requests = [];
const entered = Promise.withResolvers();
const release = Promise.withResolvers();
const stopping = Promise.withResolvers();
const executed = [];
const editor = new Map(["read", "write", "shell", "other"].map((name) => [
  name,
  {
    async execute(input, call) {
      executed.push([name, call.sessionID, input]);
      if (input.path === "capacity-128" || input.path === "capacity-129") {
        const status = spawnSync(process.argv[2], [
          "service", "status", "--socket", process.argv[3],
        ], { encoding: "utf8", timeout: 5000 });
        assert.equal(status.status, 0, status.stderr);
        assert.equal(JSON.parse(status.stdout).result.bindings, input.path === "capacity-128" ? 2 : 3);
      }
      if (input.path === "held") {
        entered.resolve();
        await release.promise;
      }
      if (input.path === "interrupted") {
        stopping.resolve();
        await once(call.signal, "abort");
        call.signal.throwIfAborted();
      }
      if (input.path === "missing") throw new Error("missing file");
      return { content: input.path, metadata: { retained: true } };
    },
  },
]));
const cleanup = await plugin.setup({
  location: { directory: process.cwd() },
  session: {
    wait({ sessionID }) {
      requests.push(sessionID);
      const idle = Promise.withResolvers();
      waits.set(sessionID, idle);
      return idle.promise;
    },
  },
  tool: {
    async transform(apply) {
      apply({ update: (key, edit) => edit(editor.get(key)) });
    },
  },
});
function run(tool, sessionID, input, signal = new AbortController().signal, id = "shared") {
  return editor.get(tool).execute(input, { sessionID, id, signal });
}
function update(policy) {
  return spawnSync(process.argv[2], [
    "update", "--socket", process.argv[3], "--agent", "app", "--policy", policy,
  ], { encoding: "utf8", timeout: 5000 });
}
async function finishAndUpdate(policy) {
  for (const idle of waits.values()) idle.resolve();
  waits.clear();
  // The native idle notification schedules an asynchronous scope release.
  for (let i = 0; i < 40; i++) {
    await delay(10);
    const result = update(policy);
    if (result.status === 0) return;
    assert.match(result.stderr, /busy/);
  }
  assert.fail("AW sessions still active after idle");
}
try {
  const pair = await Promise.all(["left", "right"].map((id) => run("read", id, { path: id })));
  assert.deepEqual(pair.map((r) => r.content), ["left", "right"]);
  assert.ok(pair.every((r) => r.metadata.retained));
  await assert.rejects(run("write", "blocked", { content: "deny" }), { code: "source_denied" });
  await assert.rejects(run("shell", "cancelled", {}, AbortSignal.abort()), { name: "AbortError" });
  await assert.rejects(run("read", "", {}), /Missing OpenCode tool identity/);
  await assert.rejects(run("read", "failed", { path: "missing" }), /missing file/);
  await run("other", "outside", { path: "outside" });
  assert.deepEqual(executed.map(([, session]) => session).sort(), ["failed", "left", "outside", "right"]);
  assert.deepEqual([...waits.keys()].sort(), ["blocked", "failed", "left", "right"]);
  await finishAndUpdate("empty.json");
  // A fresh run on the same native session can reuse its call ID and sees the new policy.
  await run("write", "blocked", { content: "deny" });
  assert.equal(executed.at(-1)[1], "blocked");
  // The write consumed the first pair of default observations. Keep the
  // original task open and admit the first overflow call in its own task.
  for (let index = 2; index <= 129; index++) {
    const path = `capacity-${index}`;
    assert.equal((await run("read", "blocked", { path }, undefined, path)).content, path);
  }
  assert.match(update("source.json").stderr, /busy/);
  await finishAndUpdate("source.json");
  await assert.rejects(run("write", "blocked", { content: "deny" }), { code: "source_denied" });

  await run("read", "reused", { path: "same" });
  await run("read", "reused", { path: "same" });
  await run("read", "reused", { path: "changed" });
  await assert.rejects(run("write", "reused", { content: "deny" }), { code: "source_denied" });
  assert.deepEqual(executed.filter(([, session]) => session === "reused").map(([, , input]) => input.path),
    ["same", "same", "changed"]);

  const held = run("read", "pair", { path: "held" }, undefined, "held");
  const controller = new AbortController();
  const interrupted = run("read", "pair", { path: "interrupted" }, controller.signal, "interrupted");
  await Promise.all([entered.promise, stopping.promise]);
  assert.deepEqual([...waits.keys()].sort(), ["blocked", "pair", "reused"]);
  assert.equal(requests.filter(id => id === "pair").length, 1);
  waits.get("pair").reject(new Error("interrupted"));
  controller.abort();
  await assert.rejects(interrupted, { name: "AbortError" });
  // This call arrives after the wait failed, while its predecessor is draining.
  const late = await run("read", "pair", { path: "late" }, undefined, "late");
  assert.equal(late.content, "late");
  assert.equal(requests.filter(id => id === "pair").length, 2);
  release.resolve();
  assert.equal((await held).content, "held");
  await finishAndUpdate("empty.json");
} finally {
  release.resolve();
  await cleanup();
}
