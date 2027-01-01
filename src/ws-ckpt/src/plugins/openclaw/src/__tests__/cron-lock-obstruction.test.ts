import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("os", async (importOriginal) => {
  const actual = await importOriginal<typeof import("os")>();
  return { ...actual, tmpdir: () => "/tmp/cron lock space" };
});

vi.mock("fs", async (importOriginal) => {
  const actual = await importOriginal<typeof import("fs")>();
  return {
    ...actual,
    mkdirSync: vi.fn(),
    rmdirSync: vi.fn(),
    accessSync: vi.fn(),
    statSync: vi.fn(),
    lstatSync: vi.fn(),
  };
});

import { lstatSync, mkdirSync, statSync } from "fs";
import { CrontabManager, LOCK_DIR, type CronSyncDiagnostics } from "../cron.js";

const mockMkdirSync = vi.mocked(mkdirSync);
const mockLstatSync = vi.mocked(lstatSync);
const mockStatSync = vi.mocked(statSync);

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers();
  vi.stubEnv("PATH", "/usr/bin:/bin");
  mockMkdirSync.mockImplementation(() => {
    throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
  });
  mockStatSync.mockReturnValue({ isFile: () => true } as ReturnType<typeof statSync>);
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe("cron lock path quoting", () => {
  it("quotes a spaced lock path in non-directory recovery guidance", async () => {
    mockLstatSync.mockReturnValue({
      isDirectory: () => false,
      isSymbolicLink: () => false,
      isFile: () => true,
    } as ReturnType<typeof lstatSync>);
    const diagnostics: CronSyncDiagnostics = {};
    const pending = CrontabManager.sync("/ws", ["0 * * * *"], { diagnostics });
    await vi.advanceTimersByTimeAsync(5100);

    expect(await pending).toBe(false);
    expect(LOCK_DIR).toContain(" ");
    expect(diagnostics.lockError?.message).toContain(`\`rm '${LOCK_DIR}'\``);
    expect(diagnostics.lockError?.message).not.toContain("rmdir");
  });

  it("quotes a spaced lock path in timeout rmdir guidance", async () => {
    mockLstatSync.mockReturnValue({
      isDirectory: () => true,
      isSymbolicLink: () => false,
      isFile: () => false,
    } as ReturnType<typeof lstatSync>);
    const diagnostics: CronSyncDiagnostics = {};
    const pending = CrontabManager.sync("/ws", ["0 * * * *"], { diagnostics });
    await vi.advanceTimersByTimeAsync(5100);

    expect(await pending).toBe(false);
    expect(diagnostics.lockError?.message).toContain(`\`rmdir '${LOCK_DIR}'\``);
  });
});
