import { describe, it, expect, beforeEach, afterEach } from "vitest";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { EnvironmentChecker } from "../environment-check.js";

/**
 * Real-PATH tests (no child_process mock) verifying EnvironmentChecker works
 * when `/usr/bin/which` is not installed (e.g., minimal Alinux 4 / RHEL 9
 * container images).
 */
describe("EnvironmentChecker without external `which` binary", () => {
  let tmpDir: string;
  let origPath: string | undefined;

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ws-ckpt-envcheck-"));
    origPath = process.env.PATH;
  });

  afterEach(() => {
    if (origPath === undefined) {
      delete process.env.PATH;
    } else {
      process.env.PATH = origPath;
    }
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  function installStubWsCkpt(statusExitCode: number, mode = 0o755): string {
    const binPath = path.join(tmpDir, "ws-ckpt");
    // Use absolute /bin/sh and shell builtins only so the stub runs even when
    // PATH contains solely tmpDir (and no `which` binary exists anywhere on PATH).
    const script = [
      "#!/bin/sh",
      'case "$1" in',
      '  --version) printf "ws-ckpt 0.7.6\\n"; exit 0 ;;',
      `  status) exit ${statusExitCode} ;;`,
      "  *) exit 2 ;;",
      "esac",
      "",
    ].join("\n");
    fs.writeFileSync(binPath, script, { encoding: "utf-8", mode });
    fs.chmodSync(binPath, mode);
    return binPath;
  }

  it("passes when ws-ckpt is on PATH even if `which` is absent", async () => {
    installStubWsCkpt(0);
    process.env.PATH = tmpDir;

    const result = await new EnvironmentChecker().check();
    expect(result.cliAvailable).toBe(true);
    expect(result.daemonRunning).toBe(true);
    expect(result.passed).toBe(true);
    expect(result.errors).toEqual([]);
  });

  it("distinguishes healthy CLI from stopped daemon when `which` is absent", async () => {
    installStubWsCkpt(1);
    process.env.PATH = tmpDir;

    const result = await new EnvironmentChecker().check();
    expect(result.cliAvailable).toBe(true);
    expect(result.daemonRunning).toBe(false);
    expect(result.passed).toBe(false);
    expect(result.errors).toHaveLength(1);
    expect(result.errors[0]).toContain("daemon");
  });

  it.each([
    [1, 0, true],
    [2, 0, true],
    [1, 1, false],
  ] as const)("checks exit status with large fd %i output and exit %i", async (fd, exit, healthy) => {
    const bin = installStubWsCkpt(exit);
    const script = fs.readFileSync(bin, "utf8").replace(
      "status)",
      `status)
        i=0
        while [ "$i" -lt 8192 ]; do
          printf '%-25s %-100s %s\\n' "ws-$i" "/work/$i" 1 >&${fd}
          i=$((i+1))
        done
       `,
    );
    fs.writeFileSync(bin, script);
    process.env.PATH = tmpDir;
    const result = await new EnvironmentChecker().check();
    expect(result.cliAvailable).toBe(true);
    expect(result.daemonRunning).toBe(healthy);
    expect(result.passed).toBe(healthy);
  });

  it("reports CLI missing when neither ws-ckpt nor `which` is on PATH", async () => {
    process.env.PATH = tmpDir;

    const result = await new EnvironmentChecker().check();
    expect(result.cliAvailable).toBe(false);
    expect(result.daemonRunning).toBe(false);
    expect(result.passed).toBe(false);
    expect(result.errors[0]).toContain("ws-ckpt CLI not found");
  });

  it("reports CLI unavailable when ws-ckpt on PATH is not executable", async () => {
    installStubWsCkpt(0, 0o644);
    process.env.PATH = tmpDir;

    const result = await new EnvironmentChecker().check();
    expect(result.cliAvailable).toBe(false);
    expect(result.daemonRunning).toBe(false);
    expect(result.passed).toBe(false);
    expect(result.errors[0]).toContain("ws-ckpt CLI not found");
  });
});
