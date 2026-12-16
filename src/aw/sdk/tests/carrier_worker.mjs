/** Exercise a packaged Node worker while an external reader checks its TID row. */
import assert from "node:assert/strict";
import { appendFileSync, readSync, statSync, writeSync } from "node:fs";
import { resolve } from "node:path";
import { Instance } from "./dist/client.mjs";
import { TidCarrier } from "./dist/tid-carrier.mjs";

const events = { "session.start": ["observe"], "session.end": ["observe"] };
const instance = new Instance({
  endpoint: resolve("state/io.sock"), target: "app", availability: "required",
  capabilities: { adapter: "sdk", version: "aw-hook-source/v1", entrypoint: "application", events },
  install: (routes) => routes.hooks.every((hook) => Object.hasOwn(events, hook.event)),
});

function checkpoint(id) {
  writeSync(1, JSON.stringify([process.pid, statSync("/proc/self/ns/pid").ino, id]) + "\n");
  const ack = Buffer.alloc(1);
  assert.equal(readSync(0, ack), 1);
  assert.equal(ack[0], 1);
}

const carrier = TidCarrier.fromMmapFile(resolve("table"), resolve("registry"));
const tasks = new Map();
try {
  assert.equal(await instance.connect(), true);
  for (const id of ["a", "b"]) {
    const task = await instance.task();
    tasks.set(id, task);
    await task.emit("session.start", { session_id: id, session_epoch: id });
  }
  for (const id of ["b", "a"]) {
    const task = tasks.get(id);
    const write = () => appendFileSync("result", id);
    carrier.runToolSync(task, id, id, () => {
      write();
      checkpoint(id);
    });
    checkpoint(null);
    await task.emit("session.end", { session_id: id, session_epoch: id, reason: "completed" });
    assert.throws(() => carrier.runToolSync(task, id, id, write), { code: "tid_carrier_session_unbound" });
  }
} finally {
  for (const task of tasks.values()) await task.close();
  await instance.close();
}
