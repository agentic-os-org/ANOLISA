import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterAll, beforeAll, expect, it, vi } from "vitest";

const workspace = "/café";
const schedule = "5 4 * * *";
let dir: string;
let table: string;
let manager: typeof import("../cron.js").CrontabManager;

beforeAll(async () => {
  // Isolate the lock and exercise the actual child process and temp file I/O.
  dir = mkdtempSync(join(tmpdir(), "ws-ckpt-test-"));
  table = join(dir, "crontab.data");
  vi.stubEnv("TMPDIR", dir);
  vi.stubEnv("PATH", dir);
  writeFileSync(join(dir, "ws-ckpt"), "", { mode: 0o700 });
  writeFileSync(join(dir, "crontab"), `#!/bin/sh
if [ "$1" = "-l" ]; then exec /bin/cat "$0.data"; fi
exec /bin/cp "$1" "$0.data"
`, { mode: 0o700 });
  manager = (await import("../cron.js")).CrontabManager;
});

afterAll(() => {
  vi.unstubAllEnvs();
  rmSync(dir, { recursive: true, force: true });
});

async function installJob(): Promise<string> {
  writeFileSync(table, "");
  expect(await manager.sync(workspace, [schedule])).toBe(true);
  const job = readFileSync(table, "utf8");
  expect(job).toContain(`checkpoint -w '${workspace}' -s`);
  return job;
}

for (const op of ["sync", "remove"]) {
  it.each([
    { eol: "\r\n", other: Buffer.from("# keep\r\n1 2 * * * true\r\n") },
    { eol: "\n", other: Buffer.from("# caf\xe9\r\n0 3 * * * echo \x80\n", "latin1") },
  ])(`${op} handles a UTF-8 job ending in $eol and preserves unrelated bytes`, async ({ eol, other }) => {
    const job = await installJob();
    writeFileSync(table, Buffer.concat([other, Buffer.from(job.replace(/\n$/, eol))]));
    expect.soft(await manager.listInstalled(workspace)).toEqual([schedule]);
    if (op === "sync") {
      expect(await manager.sync(workspace, [schedule])).toBe(true);
      expect(readFileSync(table)).toEqual(Buffer.concat([other, Buffer.from(job)]));
      expect(await manager.listInstalled(workspace)).toEqual([schedule]);
    } else {
      expect(await manager.remove(workspace)).toBe(true);
      expect(readFileSync(table)).toEqual(other);
    }
  });
}

it("does not claim an invalid byte as a literal replacement character in a selector", async () => {
  const [before, after] = (await installJob()).split(workspace);
  const other = Buffer.concat([Buffer.from(before), Buffer.from("/\x80", "latin1"), Buffer.from(after)]);
  writeFileSync(table, other);
  expect.soft(await manager.listInstalled("/\ufffd")).toEqual([]);
  expect(await manager.remove("/\ufffd")).toBe(true);
  expect(readFileSync(table)).toEqual(other);
});
