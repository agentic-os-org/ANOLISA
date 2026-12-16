/** Run with the installed SDK preload, before importing the application tool. */
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
import { join } from "node:path";

const app = createRequire(import.meta.url)("app-tools");
const { createReadToolDefinition } = await import(process.env.PI_SDK_ENTRY);
app.tool = createReadToolDefinition(process.cwd());
const [mode, sensitive] = process.argv.slice(2);
const restrictSession = mode === "--combined" || mode === "--session-only";
const file = join(process.cwd(), "document.txt");
const text = "shared Pi document";
const [readA, readB, scanControl] = [randomUUID(), randomUUID(), randomUUID()];
const results = await Promise.allSettled([
  app.readArtifact({ path: file }, "A", readA), app.readArtifact({ path: file }, "B", readB),
]);
assert.equal(results[0].status, "fulfilled");
assert.equal(results[0].value.content[0].text, text);
if (!restrictSession) {
  assert.equal(results[1].status, "fulfilled");
  assert.equal(results[1].value.content[0].text, text);
  assert.deepEqual([...app.entered].sort(), ["A", "B"]);
} else {
  assert.equal(results[1].status, "rejected");
  const denied = results[1].reason;
  assert.equal(denied.code, "source_denied");
  assert.equal(denied.sessionId, "B");
  assert.equal(denied.callId, readB);
  assert.deepEqual(app.entered, ["A"]);
}
if (mode === "--combined" || mode === "--scan-only") {
  const enteredBeforeScan = [...app.entered];
  await assert.rejects(app.readArtifact({ path: sensitive }, "A", scanControl), error => {
    assert.equal(error.callId, scanControl);
    return error.code === "source_denied" && error.sessionId === "A";
  });
  assert.deepEqual(app.entered, enteredBeforeScan);
}
await assert.rejects(async () => app.readArtifact({ path: file }), { code: "source_invalid_identity" });
console.log(JSON.stringify({ readA, readB, scanControl, entered: app.entered }));
