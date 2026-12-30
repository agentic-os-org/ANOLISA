/** Exercise Linux pipes. Node's default child stdio uses socket pairs. */
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { closeSync, constants, mkdtempSync, openSync, readFileSync, readSync, rmSync, writeSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

const script = `
  import { fixture, reply } from "${new URL("./remote-mcp-fixture.mjs", import.meta.url)}";
  const event = process.argv[1];
  const result = { content: [{ type: "text", text: "native" }], structuredContent: { count: 3 } };
  let calls = 0, checks = 0;
  const f = await fixture({
    hooks: [{ event, step: "check", assurance: "best_effort", on_error: "report",
      replace_result: event === "tool.after" }],
    policy() {
      checks++;
      if (event === "tool.before") throw new Error("callback_timeout");
      return reply();
    },
    async callTool() { calls++; return result; },
  });
  const response = await f.run();
  console.log(JSON.stringify({ calls, checks, response }));
`;

for (const event of ["tool.before", "tool.after"]) {
  for (const mode of ["writable", "broken", "full"]) {
    test(`${event} preserves the MCP result and natural exit with ${mode} stderr`, t => {
      const dir = mkdtempSync(join(tmpdir(), "aw-mcp-"));
      t.after(() => rmSync(dir, { recursive: true, force: true }));
      const pipe = join(dir, "stderr");
      execFileSync("mkfifo", [pipe], { timeout: 2000 });
      const reader = openSync(pipe, constants.O_RDONLY | constants.O_NONBLOCK);
      const writer = openSync(pipe, constants.O_WRONLY);
      t.after(() => closeSync(writer));
      if (mode === "broken") closeSync(reader);
      else t.after(() => closeSync(reader));
      if (mode === "full") {
        const fill = openSync(pipe, constants.O_WRONLY | constants.O_NONBLOCK);
        try {
          const chunk = Buffer.alloc(4096);
          assert.throws(() => {
            for (let i = 0; i < 4096; i++) writeSync(fill, chunk);
          }, { code: "EAGAIN" });
        } finally { closeSync(fill); }
      }

      const info = () => readFileSync(`/proc/self/fdinfo/${writer}`, "utf8");
      const before = info();
      const child = spawnSync(process.execPath, ["--input-type=module", "-e", script, event], {
        stdio: ["ignore", "pipe", writer], encoding: "utf8", timeout: 3000, killSignal: "SIGKILL",
      });
      assert.ifError(child.error);
      assert.equal(child.status, 0);
      assert.deepEqual(JSON.parse(child.stdout), { calls: 1, checks: 1, response: { jsonrpc: "2.0", id: 9,
        result: { content: [{ type: "text", text: "native" }], structuredContent: { count: 3 } } } });
      assert.equal(info(), before);
      if (mode === "writable") {
        const bytes = Buffer.alloc(256);
        const reason = event === "tool.before" ? "timeout" : "unsupported_result_slot";
        assert.equal(bytes.toString("utf8", 0, readSync(reader, bytes)), `AW MCP ${event} failed: ${reason}\n`);
      }
    });
  }
}
