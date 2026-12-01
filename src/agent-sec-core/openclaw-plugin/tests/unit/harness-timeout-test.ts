import assert from "node:assert/strict";
import { readFileSync, rmSync, writeFileSync } from "node:fs";
import { mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, it } from "node:test";

import { createPilotHarness } from "../e2e/pilot/harness.mjs";
import { parseArgs } from "../e2e/pilot/args.mjs";

const tempDirs: string[] = [];
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;

afterEach(() => {
  for (const dir of tempDirs.splice(0)) {
    rmSync(dir, { recursive: true, force: true });
  }
});

describe("OpenClaw E2E harness", () => {
  it("parses a prebuilt plugin package", () => {
    assert.deepEqual(parseArgs(["--plugin-package", "plugin.tgz"]), {
      pluginPackage: "plugin.tgz",
    });
  });

  it("does not accept an empty or zero PID file as published", async () => {
    const logsDir = await mkdtemp(join(tmpdir(), "openclaw-harness-pidfile-"));
    tempDirs.push(logsDir);
    const childPidFile = join(logsDir, "child.pid");

    // Reproduce the fixture's create-then-write window: the path exists while
    // the PID is not yet published. Readiness must stay pending, otherwise an
    // empty value would decode to PID 0 and defeat the stop assertion.
    writeFileSync(childPidFile, "");
    let settled = false;
    const ready = waitForPidFile(childPidFile).then((pid) => {
      settled = true;
      return pid;
    });
    await new Promise((resolve) => realSetTimeout(resolve, 50));
    assert.equal(settled, false, "an empty PID file must not be accepted as ready");

    writeFileSync(childPidFile, "0");
    await new Promise((resolve) => realSetTimeout(resolve, 50));
    assert.equal(settled, false, "PID 0 must not be accepted as ready");

    writeFileSync(childPidFile, String(process.pid));
    assert.equal(await ready, process.pid);
  });

  for (const startupDelayMs of [0, 400]) {
    it(
      `kills a timed-out command process group after ${startupDelayMs}ms startup`,
      { skip: process.platform === "win32" },
      async (t) => {
        const logsDir = await mkdtemp(join(tmpdir(), "openclaw-harness-timeout-"));
        tempDirs.push(logsDir);
        const childPidFile = join(logsDir, "child.pid");
        const result = { logsDir, steps: [] };
        const { runRequiredStep } = createPilotHarness({
          defaultCommandTimeoutMs: 250,
          pluginRoot: logsDir,
          result,
          startedProcesses: [],
          startedServers: [],
        });
        // Publish the child PID with an atomic rename so a reader never observes
        // a created-but-unwritten file, then keep the descendant alive.
        const parentScript = `
const { spawn } = require("node:child_process");
const { renameSync, writeFileSync } = require("node:fs");
setTimeout(() => {
const child = spawn(process.execPath, ["-e", "setInterval(() => {}, 30000)"], {
  stdio: ["ignore", "inherit", "inherit"],
});
const pidPath = process.argv[1];
writeFileSync(pidPath + ".tmp", String(child.pid));
renameSync(pidPath + ".tmp", pidPath);
setInterval(() => {}, 30000);
}, ${startupDelayMs});
`;
        t.mock.timers.enable({ apis: ["setTimeout"] });
        const timedOut = assert.rejects(
          runRequiredStep("timeout-process-tree", process.execPath, [
            "-e",
            parentScript,
            childPidFile,
          ]),
          (error: any) => error?.name === "StepError" && error?.step?.timedOut === true,
        );

        let cleanupDeadline: ReturnType<typeof setTimeout> | undefined;
        let childPid = 0;
        try {
          // Retain a validated positive PID before advancing the harness clock,
          // so the descendant identity is fixed before the timeout is armed.
          childPid = await waitForPidFile(childPidFile);
          assert.ok(
            Number.isInteger(childPid) && childPid > 0,
            "captured a positive descendant PID",
          );
          assert.notEqual(childPid, process.pid, "published PID is the spawned descendant");
          process.kill(childPid, 0);
          t.mock.timers.tick(250);
          await Promise.race([
            timedOut,
            new Promise<never>((_, reject) => {
              cleanupDeadline = realSetTimeout(() => {
                reject(new Error("timeout waited for the grandchild to exit naturally"));
              }, 1_500);
            }),
          ]);
        } finally {
          realClearTimeout(cleanupDeadline);
          try {
            // Fire the harness deadline (idempotent if it already fired), then
            // advance past the nested SIGKILL escalation, which is scheduled
            // relative to the advanced mock clock.
            t.mock.timers.tick(250);
            t.mock.timers.tick(5_000);
            await Promise.race([
              timedOut,
              new Promise<never>((_, reject) => {
                realSetTimeout(() => {
                  reject(new Error("harness did not settle after the escalation tick"));
                }, 3_000);
              }),
            ]);
          } finally {
            t.mock.timers.reset();
          }
        }
        await waitForProcessStop(childPid);
      },
    );
  }
});

async function waitForPidFile(pidFilePath: string): Promise<number> {
  const deadline = performance.now() + 10_000;
  while (true) {
    const content = readPublishedPid(pidFilePath);
    if (/^[1-9][0-9]*$/.test(content)) {
      return Number(content);
    }
    assert.ok(
      performance.now() < deadline,
      "command did not publish a validated positive child PID",
    );
    await new Promise((resolve) => realSetTimeout(resolve, 10));
  }
}

function readPublishedPid(pidFilePath: string): string {
  try {
    return readFileSync(pidFilePath, "utf8").trim();
  } catch (error: any) {
    if (error?.code === "ENOENT") {
      return "";
    }
    throw error;
  }
}

async function waitForProcessStop(pid: number): Promise<void> {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    let running = true;
    try {
      process.kill(pid, 0);
    } catch (error: any) {
      if (error?.code === "ESRCH") {
        return;
      }
      throw error;
    }

    if (process.platform === "linux") {
      try {
        const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
        const stateOffset = stat.lastIndexOf(")") + 2;
        const state = stat[stateOffset];
        running = state !== "Z" && state !== "X";
      } catch (error: any) {
        if (error?.code === "ENOENT") {
          return;
        }
        throw error;
      }
    }

    if (!running) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.fail(`grandchild process ${pid} remained running after the timeout`);
}
