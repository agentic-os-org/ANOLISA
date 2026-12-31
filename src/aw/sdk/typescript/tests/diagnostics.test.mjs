/** Exercise real Linux stderr descriptors without installing host error handlers. */
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  closeSync, constants, mkdtempSync, openSync, readFileSync, readSync, rmSync, writeSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

const attachment = `
  import { Admission } from "${new URL("../src/admission.mjs", import.meta.url)}";
  import { AwError } from "${new URL("../src/transport.mjs", import.meta.url)}";
  const admission = new Admission({}, { events: [] });
  admission.prepare = async () => { throw new AwError("ECONNRESET", { transport: true }); };
  await admission.prepareAttached();
`;

function child(stderr, script) {
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    stdio: ["ignore", "pipe", stderr],
    encoding: "utf8",
    timeout: 2000,
  });
  assert.ifError(result.error);
  assert.equal(result.signal, null);
  return { status: result.status, stdout: result.stdout };
}

for (const mode of ["writable", "broken", "full", "closed"]) {
  test(`an attachment fault preserves natural exit with ${mode} stderr`, (t) => {
    const dir = mkdtempSync(join(tmpdir(), "aw-stderr-"));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const pipe = join(dir, "stderr");
    execFileSync("mkfifo", [pipe], { timeout: 2000 });
    const reader = openSync(pipe, constants.O_RDONLY | constants.O_NONBLOCK);
    if (mode !== "broken") t.after(() => closeSync(reader));
    const writer = openSync(pipe, constants.O_WRONLY);
    t.after(() => closeSync(writer));
    if (mode === "broken") closeSync(reader);
    if (mode === "full") {
      const fill = openSync(pipe, constants.O_WRONLY | constants.O_NONBLOCK);
      try {
        const chunk = Buffer.alloc(4096);
        assert.throws(() => {
          for (let i = 0; i < 4096; i++) writeSync(fill, chunk);
        }, { code: "EAGAIN" });
      } finally {
        closeSync(fill);
      }
    }
    const before = readFileSync(`/proc/self/fdinfo/${writer}`, "utf8");
    const setup = mode === "closed" ? 'import { closeSync } from "node:fs"; closeSync(2);' : "";
    const native = 'setImmediate(() => console.log("continued")); process.exitCode = 7;';
    const expected = child(writer, setup + native);
    assert.deepEqual(expected, { status: 7, stdout: "continued\n" });
    const check = mode === "closed" ? "" : `
      import { readFileSync } from "node:fs";
      if (readFileSync("/proc/self/fdinfo/2", "utf8") !== ${JSON.stringify(before)})
        throw Error("changed stderr flags");
    `;
    assert.deepEqual(child(writer, setup + attachment + check + native), expected);
    assert.equal(readFileSync(`/proc/self/fdinfo/${writer}`, "utf8"), before);
    if (mode === "writable") {
      const buf = Buffer.alloc(256);
      const size = readSync(reader, buf);
      assert.equal(buf.toString("utf8", 0, size), "AW attachment unavailable for this task\n");
    }
    if (mode === "broken") {
      const hostError = 'process.stderr.write("native error");';
      const baseline = child(writer, hostError);
      assert.equal(baseline.status, 1);
      assert.deepEqual(child(writer, attachment + hostError), baseline);
    }
  });
}

test("diagnostics leave the worker's private stream and the host descriptor separate", () => {
  const module = new URL("../src/transport.mjs", import.meta.url);
  const workerCode = `
    import("${module}").then(({ diagnostics }) => {
      diagnostics.write("worker diagnostic");
      process.stderr.write("native");
    });
  `;
  const script = `
    import { Worker } from "node:worker_threads";
    process.stderr.write("host");
    const worker = new Worker(${JSON.stringify(workerCode)}, { eval: true, stderr: true });
    worker.stderr.pipe(process.stdout);
  `;
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    timeout: 3000,
    encoding: "utf8",
  });
  assert.ifError(result.error);
  assert.equal(result.status, 0);
  assert.equal(result.stdout, "native");
  assert.equal(result.stderr, "host");
});
