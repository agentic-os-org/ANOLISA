import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("node:fs");
vi.mock("node:os", () => ({ default: { homedir: () => "/home/test" }, tmpdir: () => "/tmp" }));

import fs from "node:fs";
import path from "node:path";
import { loadPersistedConfig, persistConfig } from "../persist.js";
import { PluginConfigManager } from "../config.js";

const mockExistsSync = fs.existsSync as ReturnType<typeof vi.fn>;
const mockReadFileSync = fs.readFileSync as ReturnType<typeof vi.fn>;
const mockWriteFileSync = fs.writeFileSync as ReturnType<typeof vi.fn>;
const mockMkdirSync = fs.mkdirSync as ReturnType<typeof vi.fn>;
const mockRenameSync = fs.renameSync as ReturnType<typeof vi.fn>;
const mockUnlinkSync = fs.unlinkSync as ReturnType<typeof vi.fn>;
const mockRmSync = fs.rmSync as ReturnType<typeof vi.fn>;

beforeEach(() => {
  // resetAllMocks (not clearAllMocks): implementations installed by an
  // earlier test must not leak into the next one.
  vi.resetAllMocks();
  vi.stubEnv("OPENCLAW_STATE_DIR", undefined);
  vi.stubEnv("OPENCLAW_HOME", undefined);
  // Deletion guards: cleanup may only ever remove the temp file the write
  // just created. A delete of anything else — e.g. the final config in a
  // future "clean up the corrupt config" edit — must fail the test instead
  // of passing silently.
  mockUnlinkSync.mockImplementation((p: unknown) => {
    throw new Error(`unexpected unlinkSync: ${p}`);
  });
  mockRmSync.mockImplementation((p: unknown) => {
    if (typeof p === "string" && p.includes("ws-ckpt.json.tmp.")) return undefined;
    throw new Error(`unexpected rmSync: ${p}`);
  });
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("loadPersistedConfig", () => {
  it("returns empty when file does not exist", () => {
    mockExistsSync.mockReturnValue(false);
    expect(loadPersistedConfig()).toEqual({});
  });

  it("returns parsed fields from valid JSON", () => {
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue(
      JSON.stringify({ autoCheckpoint: true, workspace: "/ws", cronSchedules: ["0 * * * *"] })
    );
    const cfg = loadPersistedConfig();
    expect(cfg.autoCheckpoint).toBe(true);
    expect(cfg.workspace).toBe("/ws");
    expect(cfg.cronSchedules).toEqual(["0 * * * *"]);
  });

  it("returns only autoCheckpoint when only that is set", () => {
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue(JSON.stringify({ autoCheckpoint: false }));
    const cfg = loadPersistedConfig();
    expect(cfg.autoCheckpoint).toBe(false);
    expect(cfg.workspace).toBeUndefined();
  });

  it("returns empty for non-object JSON", () => {
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue('"string"');
    expect(loadPersistedConfig()).toEqual({});
  });

  it("returns empty for array JSON", () => {
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue("[1,2,3]");
    expect(loadPersistedConfig()).toEqual({});
  });

  it("returns empty for invalid JSON", () => {
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue("{bad}");
    expect(loadPersistedConfig()).toEqual({});
  });

  it("filters non-string cronSchedules entries", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue(
      JSON.stringify({ cronSchedules: ["0 * * * *", 123, null] })
    );
    const cfg = loadPersistedConfig();
    expect(cfg.cronSchedules).toEqual(["0 * * * *"]);
    expect(warnSpy).toHaveBeenCalledTimes(1);
    expect(warnSpy.mock.calls[0][0]).toContain("[123]");
    warnSpy.mockRestore();
  });

  it("warns when persisted cronSchedules [123] flows into PluginConfigManager", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue(JSON.stringify({ cronSchedules: [123] }));
    const manager = new PluginConfigManager(loadPersistedConfig());
    expect(manager.getConfig().cronSchedules).toEqual([]);
    expect(warnSpy).toHaveBeenCalledTimes(1);
    expect(warnSpy.mock.calls[0][0]).toContain("[123]");
    warnSpy.mockRestore();
  });

  it("warns when persisted non-array cronSchedules 42 flows into PluginConfigManager", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue(JSON.stringify({ cronSchedules: 42 }));
    const manager = new PluginConfigManager(loadPersistedConfig());
    expect(manager.getConfig().cronSchedules).toEqual([]);
    expect(warnSpy).toHaveBeenCalledTimes(1);
    expect(warnSpy.mock.calls[0][0]).toContain("number");
    warnSpy.mockRestore();
  });

  it("returns empty on read error", () => {
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockImplementation(() => { throw new Error("EACCES"); });
    expect(loadPersistedConfig()).toEqual({});
  });

  it("respects OPENCLAW_STATE_DIR env var", () => {
    vi.stubEnv("OPENCLAW_STATE_DIR", "/custom/dir");
    mockExistsSync.mockReturnValue(true);
    mockReadFileSync.mockReturnValue(JSON.stringify({ workspace: "/ws" }));
    loadPersistedConfig();
    expect(mockReadFileSync).toHaveBeenCalledWith(
      path.join("/custom/dir", "ws-ckpt.json"),
      "utf-8"
    );
  });
});

describe("persistConfig", () => {
  beforeEach(() => {
    mockReadFileSync.mockImplementation(() => {
      throw Object.assign(new Error("config does not exist"), { code: "ENOENT" });
    });
  });

  it("creates the config when the first read returns ENOENT", () => {
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockReturnValue(undefined);

    const err = persistConfig({ autoCheckpoint: true });
    expect(err).toBe("");
    const configPath = path.join("/home/test", ".openclaw", "ws-ckpt.json");
    expect(mockExistsSync).not.toHaveBeenCalled();
    expect(mockReadFileSync).toHaveBeenCalledWith(configPath, "utf-8");
    expect(mockMkdirSync).toHaveBeenCalledWith(path.dirname(configPath), { recursive: true });
    expect(JSON.parse(mockWriteFileSync.mock.calls[0][1] as string)).toEqual({ autoCheckpoint: true });
    expect(mockRenameSync).toHaveBeenCalledWith(mockWriteFileSync.mock.calls[0][0], configPath);
  });

  it("merges with existing config", () => {
    mockReadFileSync.mockReturnValue(JSON.stringify({ workspace: "/old" }));
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockReturnValue(undefined);

    const err = persistConfig({ autoCheckpoint: true });
    expect(err).toBe("");
    const written = JSON.parse(
      (mockWriteFileSync.mock.calls[0][1] as string).trim()
    );
    expect(written.workspace).toBe("/old");
    expect(written.autoCheckpoint).toBe(true);
  });

  it("starts fresh when existing file has invalid JSON", () => {
    mockReadFileSync.mockReturnValue("{bad}");
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockReturnValue(undefined);

    const err = persistConfig({ workspace: "/new" });
    expect(err).toBe("");
    expect(JSON.parse(mockWriteFileSync.mock.calls[0][1] as string)).toEqual({ workspace: "/new" });
    expect(mockRenameSync).toHaveBeenCalledTimes(1);
  });

  it.each(["EIO", "EACCES"])("returns %s read errors without modifying the config", (code: string) => {
    mockExistsSync.mockReturnValue(false);
    mockReadFileSync.mockImplementation(() => {
      throw Object.assign(new Error(`read ${code}`), { code });
    });

    const err = persistConfig({ autoCheckpoint: true });
    expect(err).toContain(`read ${code}`);
    expect(mockReadFileSync).toHaveBeenCalledTimes(1);
    expect(mockMkdirSync).not.toHaveBeenCalled();
    expect(mockWriteFileSync).not.toHaveBeenCalled();
    expect(mockRenameSync).not.toHaveBeenCalled();
    expect(mockRmSync).not.toHaveBeenCalled();
  });

  it("starts fresh when existing file is array", () => {
    mockReadFileSync.mockReturnValue("[1]");
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockReturnValue(undefined);

    const err = persistConfig({ workspace: "/new" });
    expect(err).toBe("");
    const written = JSON.parse(
      (mockWriteFileSync.mock.calls[0][1] as string).trim()
    );
    expect(written.workspace).toBe("/new");
  });

  it("returns error message on write failure", () => {
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockImplementation(() => { throw new Error("disk full"); });

    const err = persistConfig({ autoCheckpoint: true });
    expect(err).toContain("disk full");
  });

  it("respects OPENCLAW_STATE_DIR env var", () => {
    vi.stubEnv("OPENCLAW_STATE_DIR", "/custom");
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockReturnValue(undefined);

    persistConfig({ workspace: "/ws" });
    expect(mockRenameSync).toHaveBeenCalledWith(
      expect.stringContaining(path.join("/custom", "ws-ckpt.json.tmp.")),
      path.join("/custom", "ws-ckpt.json")
    );
  });

  it("removes only the temp file when the rename fails", () => {
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockImplementation(() => { throw new Error("EISDIR"); });

    const err = persistConfig({ autoCheckpoint: true });
    expect(err).toContain("EISDIR");

    expect(mockRmSync).toHaveBeenCalledTimes(1);
    const rmPath = mockRmSync.mock.calls[0][0] as string;
    expect(rmPath).toBe(mockWriteFileSync.mock.calls[0][0] as string);
    expect(rmPath).toContain("ws-ckpt.json.tmp.");
    expect(mockRmSync.mock.calls[0][1]).toEqual({ force: true });
    expect(mockUnlinkSync).not.toHaveBeenCalled();
  });

  it("removes a partial temp file when the write fails", () => {
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockImplementation(() => { throw new Error("ENOSPC"); });

    const err = persistConfig({ autoCheckpoint: true });
    expect(err).toContain("ENOSPC");

    expect(mockRmSync).toHaveBeenCalledTimes(1);
    const rmPath = mockRmSync.mock.calls[0][0] as string;
    expect(rmPath).toContain("ws-ckpt.json.tmp.");
    expect(rmPath).toContain(`.tmp.${process.pid}`);
    expect(mockRmSync.mock.calls[0][1]).toEqual({ force: true });
    expect(mockUnlinkSync).not.toHaveBeenCalled();
  });

  it("leaves the configuration alone after a successful rename", () => {
    mockMkdirSync.mockReturnValue(undefined);
    mockWriteFileSync.mockReturnValue(undefined);
    mockRenameSync.mockReturnValue(undefined);

    expect(persistConfig({ autoCheckpoint: true })).toBe("");

    expect(mockRmSync).not.toHaveBeenCalled();
    expect(mockUnlinkSync).not.toHaveBeenCalled();
  });

  it("reports both the write and cleanup errors when both operations fail", () => {
    mockWriteFileSync.mockImplementation(() => { throw new Error("disk full"); });
    mockRmSync.mockImplementation(() => { throw new Error("permission denied"); });

    expect(persistConfig({ autoCheckpoint: true }))
      .toBe("disk full (temporary file cleanup failed: permission denied)");
    expect(mockRenameSync).not.toHaveBeenCalled();
    expect(mockRmSync).toHaveBeenCalledExactlyOnceWith(mockWriteFileSync.mock.calls[0][0], { force: true });
  });
});
