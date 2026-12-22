import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// Mock child_process so CommandExecutor (used in explicit-workspace paths) works
vi.mock("child_process", () => {
  const sym = Symbol.for("nodejs.util.promisify.custom");
  const promisifiedFn = vi.fn();
  const fn = vi.fn();
  (fn as any)[sym] = promisifiedFn;
  return { execFile: fn };
});

import { execFile } from "child_process";
import {
  textToolResult,
  handleCheckpoint,
  handleRollback,
  handleListCheckpoints,
  handleDelete,
  handleDiff,
  handleStatus,
  handleConfig,
} from "../handlers.js";
import {
  pluginState,
  UNAVAILABLE_MSG,
  takeRollbackWorkspaces,
  beginWorkspaceSetup,
} from "../state.js";
import { CrontabManager } from "../cron.js";
import { registerTools } from "../tool-registry.js";
import { BtrfsManager } from "../btrfs-manager.js";
import type { OpenClawPluginApi } from "../../types-shim.js";

const promisifiedMock = (execFile as any)[
  Symbol.for("nodejs.util.promisify.custom")
] as ReturnType<typeof vi.fn>;

// ---------------------------------------------------------------------------
// textToolResult
// ---------------------------------------------------------------------------

describe("textToolResult", () => {
  it("wraps text in content array", () => {
    const r = textToolResult("hello");
    expect(r.content).toEqual([{ type: "text", text: "hello" }]);
    expect(r.details).toBeUndefined();
  });

  it("sets status failed when isError", () => {
    const r = textToolResult("oops", true);
    expect(r.details).toEqual({ status: "failed" });
  });

  it("no details when isError is false", () => {
    const r = textToolResult("ok", false);
    expect(r.details).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// Handler tests with pluginState mocked
// ---------------------------------------------------------------------------

describe("handlers — unavailable state", () => {
  let origManager: typeof pluginState.manager;
  let origReady: typeof pluginState.environmentReady;
  let origConfig: typeof pluginState.resolvedConfig;

  beforeEach(() => {
    origManager = pluginState.manager;
    origReady = pluginState.environmentReady;
    origConfig = pluginState.resolvedConfig;
    pluginState.manager = null;
    pluginState.environmentReady = false;
    pluginState.resolvedConfig = null;
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
  });

  it("handleCheckpoint returns unavailable", async () => {
    const r = await handleCheckpoint();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });

  it("handleRollback returns unavailable", async () => {
    const r = await handleRollback();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });

  it("handleListCheckpoints returns unavailable", async () => {
    const r = await handleListCheckpoints();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });

  it("handleDelete returns unavailable", async () => {
    const r = await handleDelete();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });

  it("handleDiff returns unavailable", async () => {
    const r = await handleDiff();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });

  it("handleStatus returns unavailable", async () => {
    const r = await handleStatus();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });

  it("handleConfig returns unavailable when no resolvedConfig", async () => {
    const r = await handleConfig();
    expect(r.isError).toBe(true);
    expect(r.text).toBe(UNAVAILABLE_MSG);
  });
});

// ---------------------------------------------------------------------------
// Handler validation tests (with mock manager)
// ---------------------------------------------------------------------------

describe("handlers — validation", () => {
  let origManager: typeof pluginState.manager;
  let origReady: typeof pluginState.environmentReady;
  let origConfig: typeof pluginState.resolvedConfig;
  let mockManager: any;

  beforeEach(() => {
    vi.clearAllMocks();
    origManager = pluginState.manager;
    origReady = pluginState.environmentReady;
    origConfig = pluginState.resolvedConfig;

    mockManager = {
      createCheckpoint: vi.fn(),
      rollback: vi.fn(),
      getWorkspacePath: vi.fn().mockReturnValue("/ws"),
      listCheckpoints: vi.fn(),
      execDiffRaw: vi.fn(),
      getStatus: vi.fn(),
      getStore: vi.fn().mockReturnValue({ remove: vi.fn() }),
    };
    pluginState.manager = mockManager as unknown as BtrfsManager;
    pluginState.environmentReady = true;
    pluginState.resolvedConfig = { workspace: "/ws", autoCheckpoint: false };
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
    pluginState.rollbackWorkspacesBySession.clear();
  });

  it("handleCheckpoint requires id", async () => {
    const r = await handleCheckpoint(JSON.stringify({}));
    expect(r.isError).toBe(true);
    expect(r.text).toContain("id");
  });

  it("handleCheckpoint success via manager", async () => {
    mockManager.createCheckpoint.mockResolvedValue({
      success: true,
      message: "Checkpoint created: snap1",
      snapshot: "snap1",
    });
    const r = await handleCheckpoint(JSON.stringify({ id: "snap1" }));
    expect(r.isError).toBe(false);
    expect(r.text).toContain("snap1");
  });

  it("handleCheckpoint skipped", async () => {
    mockManager.createCheckpoint.mockResolvedValue({
      success: true,
      skipped: true,
      reason: "Empty workspace",
      message: "Empty workspace",
    });
    const r = await handleCheckpoint(JSON.stringify({ id: "snap1" }));
    expect(r.isError).toBe(false);
    expect(r.text).toContain("Empty workspace");
  });

  it("handleRollback requires target", async () => {
    const r = await handleRollback();
    expect(r.isError).toBe(true);
    expect(r.text).toContain("target");
  });

  it("handleRollback success via manager", async () => {
    mockManager.rollback.mockResolvedValue({
      success: true,
      target: "snap1",
      message: "Rolled back to snap1",
    });
    const r = await handleRollback("snap1", undefined, undefined, false, { sessionKey: "test" });
    expect(r.isError).toBe(false);
    expect(r.text).toContain("snap1");
  });

  it("handleRollback records the restored workspace on success", async () => {
    mockManager.rollback.mockResolvedValue({
      success: true,
      target: "snap1",
      message: "Rolled back to snap1",
    });
    pluginState.rollbackWorkspacesBySession.clear();
    await handleRollback("snap1", undefined, undefined, false, { sessionKey: "test" });
    expect(takeRollbackWorkspaces({ sessionKey: "test" })).toEqual(new Set(["/ws"]));
  });

  it("handleRollback does not record a restored workspace on preview", async () => {
    mockManager.rollback.mockResolvedValue({
      success: true,
      target: "snap1",
      message: "Preview",
    });
    pluginState.rollbackWorkspacesBySession.clear();
    await handleRollback("snap1", undefined, undefined, true, { sessionKey: "test" });
    expect(takeRollbackWorkspaces({ sessionKey: "test" })).toBeUndefined();
  });

  it("handleRollback does not record a restored workspace on failure", async () => {
    mockManager.rollback.mockResolvedValue({
      success: false,
      message: "failed",
    });
    pluginState.rollbackWorkspacesBySession.clear();
    await handleRollback("snap1", undefined, undefined, false, { sessionKey: "test" });
    expect(takeRollbackWorkspaces({ sessionKey: "test" })).toBeUndefined();
  });

  it("handleListCheckpoints empty", async () => {
    mockManager.listCheckpoints.mockResolvedValue([]);
    const r = await handleListCheckpoints();
    expect(r.isError).toBe(false);
    expect(r.text).toContain("No checkpoints");
  });

  it("handleListCheckpoints reports list failure", async () => {
    mockManager.listCheckpoints.mockRejectedValue(new Error("page two failed"));
    const r = await handleListCheckpoints();
    expect(r.isError).toBe(true);
    expect(r.text).toContain("page two failed");
  });

  it.each(["full", "summary"])("shows snapshot state in %s rows", async (detail) => {
    const base = { createdAt: "today", detail, omittedFields: ["message"] };
    mockManager.listCheckpoints.mockResolvedValue([
      { ...base, snapshot: "plain", missing: false, pinned: false },
      { ...base, snapshot: "lost", missing: true, pinned: false },
      { ...base, snapshot: "keep", missing: false, pinned: true },
      { ...base, snapshot: "both", missing: true, pinned: true },
      { ...base, snapshot: "old" },
    ]);
    const { text } = await handleListCheckpoints();
    expect(text).toMatch(/Missing +Pinned/);
    expect(text).toMatch(/^plain +today +no +no/m);
    expect(text).toMatch(/^lost +today +yes +no/m);
    expect(text).toMatch(/^keep +today +no +yes/m);
    expect(text).toMatch(/^both +today +yes +yes/m);
    expect(text).toMatch(/^old +today +\? +\?/m);
    if (detail === "summary") expect(text).toContain("summary (omitted: message)");
  });

  it("handleListCheckpoints with data", async () => {
    mockManager.listCheckpoints.mockResolvedValue([
      { snapshot: "s1", createdAt: "2024-01-01T00:00:00Z", message: "first" },
      { snapshot: "s2", createdAt: "2024-01-02T00:00:00Z" },
    ]);
    const r = await handleListCheckpoints();
    expect(r.isError).toBe(false);
    expect(r.text).toContain("s1");
    expect(r.text).toContain("s2");
  });

  it("renders a list larger than the argument limit of a single function call", async () => {
    const count = 140_000;
    const row = { snapshot: "middle", createdAt: "2024-01-01T00:00:00Z" };
    const rows = Array(count).fill(row);
    rows[0] = { ...row, snapshot: "first" };
    rows[count - 1] = { ...row, snapshot: "last" };
    mockManager.listCheckpoints.mockResolvedValue(rows);

    const result = await handleListCheckpoints();
    expect(result.isError).toBe(false);
    expect(result.text.split("\n")).toHaveLength(count + 4);
    expect(result.text).toContain("\nfirst  ");
    expect(result.text).toMatch(/\nlast  [^\n]+$/);
  });

  it("keeps wide metadata intact without widening every short row to match", async () => {
    const metadata = { note: "x".repeat(4096) };
    const createdAt = "2024-01-01T00:00:00Z";
    mockManager.listCheckpoints.mockResolvedValue([
      { snapshot: "wide", createdAt, metadata },
      { snapshot: "short", createdAt, message: "next" },
    ]);

    const result = await handleListCheckpoints();
    expect(result.isError).toBe(false);
    const lines = result.text.split("\n");
    expect(lines[4]).toContain(JSON.stringify(metadata));
    expect(lines[4]).toContain("  full");
    expect(lines[5]).toContain("next");
    for (const index of [2, 3, 5]) {
      expect(lines[index].length).toBeLessThan(512);
    }
  });

  it("handleDelete requires snapshot", async () => {
    const r = await handleDelete();
    expect(r.isError).toBe(true);
    expect(r.text).toContain("snapshot");
  });

  it("handleDiff requires from", async () => {
    const r = await handleDiff();
    expect(r.isError).toBe(true);
    expect(r.text).toContain("from");
  });

  it("handleDiff success", async () => {
    mockManager.execDiffRaw.mockResolvedValue({
      success: true,
      text: "file.txt changed",
    });
    const r = await handleDiff("a", "b");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("file.txt");
  });

  it("handleStatus success", async () => {
    mockManager.getStatus.mockResolvedValue({
      success: true,
      daemonRunning: true,
      message: "daemon ok",
    });
    const r = await handleStatus();
    expect(r.isError).toBe(false);
    expect(r.text).toContain("daemon ok");
  });

  it("handleStatus failure", async () => {
    mockManager.getStatus.mockResolvedValue({
      success: false,
      daemonRunning: false,
      message: "daemon down",
    });
    const r = await handleStatus();
    expect(r.isError).toBe(true);
    expect(r.text).toContain("daemon down");
  });

  it.each([
    ["unbound after failed switch", null],
    ["bound to stale previous workspace", "/ws-old"],
  ])("guards list, diff, and status when default workspace is %s", async (_label, boundPath) => {
    pluginState.resolvedConfig = { workspace: "/ws-new", autoCheckpoint: false };
    mockManager.getWorkspacePath.mockReturnValue(boundPath);

    const listRes = await handleListCheckpoints();
    expect(listRes.isError).toBe(true);
    expect(listRes.text).toContain("Default workspace /ws-new is not ready");
    expect(listRes.text).not.toContain("workspace is active");
    expect(mockManager.listCheckpoints).not.toHaveBeenCalled();

    const diffRes = await handleDiff("snap-1", "snap-2");
    expect(diffRes.isError).toBe(true);
    expect(diffRes.text).toContain("Default workspace /ws-new is not ready");
    expect(mockManager.execDiffRaw).not.toHaveBeenCalled();

    const statusRes = await handleStatus();
    expect(statusRes.isError).toBe(true);
    expect(statusRes.text).toContain("Default workspace /ws-new is not ready");
    expect(mockManager.getStatus).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// Explicit workspace paths (checkpoint / rollback / delete)
// ---------------------------------------------------------------------------

describe("handlers — explicit workspace", () => {
  let origManager: typeof pluginState.manager;
  let origReady: typeof pluginState.environmentReady;
  let origConfig: typeof pluginState.resolvedConfig;
  let origCwd: () => string;

  beforeEach(() => {
    promisifiedMock.mockReset();
    origManager = pluginState.manager;
    origReady = pluginState.environmentReady;
    origConfig = pluginState.resolvedConfig;
    origCwd = process.cwd;

    pluginState.manager = {
      createCheckpoint: vi.fn(),
      rollback: vi.fn(),
      getWorkspacePath: vi.fn().mockReturnValue("/ws"),
      listCheckpoints: vi.fn(),
      getStore: vi.fn().mockReturnValue({ remove: vi.fn() }),
      execDiffRaw: vi.fn(),
      getStatus: vi.fn(),
    } as any;
    pluginState.environmentReady = true;
    pluginState.resolvedConfig = { workspace: "/ws", autoCheckpoint: false };

    // Ensure cwd is outside workspace
    process.cwd = () => "/home/user";
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
    process.cwd = origCwd;
  });

  // --- checkpoint with explicit workspace ---
  it("checkpoint explicit workspace success", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "done", stderr: "" });
    const r = await handleCheckpoint(
      JSON.stringify({ id: "snap1", workspace: "/explicit" }),
    );
    expect(r.isError).toBe(false);
    expect(r.text).toContain("snap1");
  });

  it("checkpoint explicit workspace CLI failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "already exists";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleCheckpoint(
      JSON.stringify({ id: "snap1", workspace: "/explicit" }),
    );
    expect(r.isError).toBe(true);
  });

  it("checkpoint explicit workspace exception", async () => {
    promisifiedMock.mockRejectedValue(new Error("boom"));
    const r = await handleCheckpoint(
      JSON.stringify({ id: "snap1", workspace: "/explicit" }),
    );
    expect(r.isError).toBe(true);
    expect(r.text).toContain("boom");
  });

  it("checkpoint explicit workspace skipped (empty)", async () => {
    promisifiedMock.mockResolvedValue({
      stdout: "",
      stderr: "\u001b[33m⚠ Empty workspace, no snapshot created.\u001b[0m\n",
    });
    const r = await handleCheckpoint(
      JSON.stringify({ id: "snap1", workspace: "/explicit" }),
    );
    expect(r.isError).toBe(false);
    expect(r.text).toContain("Empty workspace");
  });

  it("rollback explicit workspace preview", async () => {
    promisifiedMock.mockResolvedValue({
      stdout: "\u001b[1mRollback preview\u001b[0m\nM  file.txt\n",
      stderr: "",
    });
    const r = await handleRollback("snap1", "/explicit", undefined, true);
    expect(r.isError).toBe(false);
    expect(r.text).toContain("M  file.txt");
    const args = promisifiedMock.mock.calls[0][1];
    expect(args).toContain("--preview");
  });

  it("checkpoint explicit workspace cwd inside", async () => {
    process.cwd = () => "/explicit/sub";
    const r = await handleCheckpoint(
      JSON.stringify({ id: "snap1", workspace: "/explicit" }),
    );
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Refused");
  });

  // --- rollback with explicit workspace ---
  it("rollback explicit workspace success", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "rolled back", stderr: "" });
    const r = await handleRollback("snap1", "/explicit");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("snap1");
  });

  it("rollback explicit workspace CLI failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "Snapshot not found";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleRollback("snap1", "/explicit");
    expect(r.isError).toBe(true);
  });

  it("rollback explicit workspace exception", async () => {
    promisifiedMock.mockRejectedValue(new Error("kaboom"));
    const r = await handleRollback("snap1", "/explicit");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("kaboom");
  });

  it("rollback explicit workspace cwd inside", async () => {
    process.cwd = () => "/explicit";
    const r = await handleRollback("snap1", "/explicit");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Refused");
  });

  // --- rollback cwd inside default workspace ---
  it("rollback cwd inside default workspace", async () => {
    process.cwd = () => "/ws/sub";
    const r = await handleRollback("snap1", undefined, undefined, false, { sessionKey: "test" });
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Refused");
  });

  // --- checkpoint cwd inside default workspace ---
  it("checkpoint cwd inside default workspace", async () => {
    process.cwd = () => "/ws/sub";
    const r = await handleCheckpoint(JSON.stringify({ id: "snap1" }));
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Refused");
  });

  // --- delete success ---
  it("delete success via CommandExecutor", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "deleted", stderr: "" });
    const r = await handleDelete("snap1", "/ws");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("snap1");
  });

  it("delete CLI failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "Snapshot not found";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleDelete("snap1", "/ws");
    expect(r.isError).toBe(true);
  });

  it("delete exception", async () => {
    promisifiedMock.mockRejectedValue(new Error("boom"));
    const r = await handleDelete("snap1", "/ws");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("boom");
  });

  it("delete no workspace available", async () => {
    pluginState.resolvedConfig = { workspace: "", autoCheckpoint: false };
    const r = await handleDelete("snap1");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("No workspace");
  });

  it.each([
    { workspace: "/ws", active: "/ws", deletedId: "active-id", evicts: true },
    { workspace: "active-id", active: "/ws", deletedId: "active-id", evicts: true },
    { workspace: "/ws", active: "active-id", deletedId: "active-id", evicts: true },
    { workspace: "/alias", active: "/ws", deletedId: "active-id", evicts: true },
    { workspace: "other-id", active: "/ws", deletedId: "other-id", evicts: false },
    { workspace: "/other-ws", active: "/ws", deletedId: "other-id", evicts: false },
  ])("delete in $workspace evicts only from the matching active workspace $active", async ({ workspace, active, deletedId, evicts }) => {
    const manager = pluginState.manager!;
    vi.mocked(manager.getWorkspacePath).mockReturnValue(active);
    const remove = manager.getStore().remove;
    const registration = (id: string) => ({ stdout: JSON.stringify({ workspaces: [{ ws_id: id }] }), stderr: "" });
    promisifiedMock
      .mockResolvedValueOnce({ stdout: "deleted", stderr: "" })
      .mockResolvedValueOnce(registration(deletedId))
      .mockResolvedValueOnce(registration("active-id"));

    expect(await handleDelete("daily", workspace)).toEqual({ text: "Snapshot daily deleted", isError: false });
    expect(promisifiedMock).toHaveBeenNthCalledWith(
      1, "ws-ckpt", ["delete", "--workspace", workspace, "--snapshot", "daily", "--force"], expect.any(Object),
    );
    expect(promisifiedMock).toHaveBeenCalledTimes(workspace === active ? 1 : 3);
    if (workspace !== active) {
      expect(promisifiedMock).toHaveBeenNthCalledWith(
        2, "ws-ckpt", ["status", "--workspace", workspace, "--format", "json"], expect.any(Object),
      );
      expect(promisifiedMock).toHaveBeenNthCalledWith(
        3, "ws-ckpt", ["status", "--workspace", active, "--format", "json"], expect.any(Object),
      );
    }
    if (evicts) {
      expect(remove).toHaveBeenCalledExactlyOnceWith("daily");
    } else {
      expect(remove).not.toHaveBeenCalled();
    }
  });

  it("reports a successful delete when the cache target lookup fails", async () => {
    promisifiedMock
      .mockResolvedValueOnce({ stdout: "Completed in 2ms", stderr: "" })
      .mockRejectedValue(new Error("daemon disconnected"));

    expect(await handleDelete("daily", "active-id")).toEqual({
      text: "Snapshot daily deleted (Completed in 2ms)",
      isError: false,
    });
    expect(promisifiedMock).toHaveBeenNthCalledWith(
      2, "ws-ckpt", ["status", "--workspace", "active-id", "--format", "json"], expect.any(Object),
    );
    expect(pluginState.manager!.getStore().remove).not.toHaveBeenCalled();
  });

  it("leaves the active cache alone when the workspace switches during lookup", async () => {
    const manager = pluginState.manager!;
    const remove = manager.getStore().remove;
    const report = { stdout: '{"workspaces":[{"ws_id":"active-id"}]}', stderr: "" };
    promisifiedMock
      .mockResolvedValueOnce({ stdout: "deleted", stderr: "" })
      .mockImplementationOnce(async () => {
        vi.mocked(manager.getWorkspacePath).mockReturnValue("/other-ws");
        return report;
      })
      .mockResolvedValueOnce(report);

    expect((await handleDelete("daily", "active-id")).isError).toBe(false);
    expect(remove).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// handleConfig tests
// ---------------------------------------------------------------------------

describe("handleConfig", () => {
  let origConfig: typeof pluginState.resolvedConfig;
  let origCwd: () => string;

  beforeEach(() => {
    vi.clearAllMocks();
    origConfig = pluginState.resolvedConfig;
    origCwd = process.cwd;
    pluginState.resolvedConfig = { workspace: "/ws", autoCheckpoint: false };
    process.cwd = () => "/home/user";
  });

  afterEach(() => {
    pluginState.resolvedConfig = origConfig;
    process.cwd = origCwd;
  });

  it("unknown action returns error", async () => {
    const r = await handleConfig("destroy");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Unknown action");
  });

  it("update without key returns error", async () => {
    const r = await handleConfig("update");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("key");
  });

  it("update unknown key returns error", async () => {
    const r = await handleConfig("update", "unknownKey", "val");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Unknown config key");
  });

  it("update autoCheckpoint without value returns error", async () => {
    const r = await handleConfig("update", "autoCheckpoint");
    expect(r.isError).toBe(true);
  });

  it("update autoCheckpoint with invalid value returns error", async () => {
    const r = await handleConfig("update", "autoCheckpoint", "maybe");
    expect(r.isError).toBe(true);
  });

  it("update autoCheckpoint true", async () => {
    const r = await handleConfig("update", "autoCheckpoint", "true");
    expect(r.isError).toBe(false);
    expect(pluginState.resolvedConfig!.autoCheckpoint).toBe(true);
  });

  it("update autoCheckpoint false", async () => {
    pluginState.resolvedConfig!.autoCheckpoint = true;
    const r = await handleConfig("update", "autoCheckpoint", "false");
    expect(r.isError).toBe(false);
    expect(pluginState.resolvedConfig!.autoCheckpoint).toBe(false);
  });

  it("update autoCheckpoint accepts aliases", async () => {
    for (const val of ["1", "yes", "on", "enabled"]) {
      pluginState.resolvedConfig!.autoCheckpoint = false;
      const r = await handleConfig("update", "autoCheckpoint", val);
      expect(r.isError).toBe(false);
      expect(pluginState.resolvedConfig!.autoCheckpoint).toBe(true);
    }
  });

  it("update autoCheckpoint true with cwd inside workspace", async () => {
    process.cwd = () => "/ws/sub";
    const r = await handleConfig("update", "autoCheckpoint", "true");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Refused");
  });

  it("update workspace without value returns error", async () => {
    const r = await handleConfig("update", "workspace");
    expect(r.isError).toBe(true);
  });

  it("update workspace", async () => {
    const migrateSpy = vi.spyOn(CrontabManager, "migrate").mockResolvedValue([]);
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("");
    const r = await handleConfig("update", "workspace", "/new/path");
    expect(r.isError).toBe(false);
    expect(pluginState.resolvedConfig!.workspace).toBe("/new/path");
    migrateSpy.mockRestore();
    persistSpy.mockRestore();
  });

  it("update workspace refuses when cwd is inside the new workspace", async () => {
    const migrateSpy = vi.spyOn(CrontabManager, "migrate").mockResolvedValue([]);
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("");
    process.cwd = () => "/new/path/sub";
    const r = await handleConfig("update", "workspace", "/new/path");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Refused");
    expect(pluginState.resolvedConfig!.workspace).toBe("/ws");
    expect(migrateSpy).not.toHaveBeenCalled();
    expect(persistSpy).not.toHaveBeenCalled();
    migrateSpy.mockRestore();
    persistSpy.mockRestore();
  });

  it.each(["returns false", "throws"])("saves the workspace and allows a retry when setup %s", async (failure) => {
    const migrateSpy = vi.spyOn(CrontabManager, "migrate").mockResolvedValue([]);
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("");
    const origManager = pluginState.manager;
    const ensureWorkspace = vi.fn().mockResolvedValue(true);
    if (failure === "throws") ensureWorkspace.mockRejectedValueOnce(new Error("daemon unavailable"));
    else ensureWorkspace.mockResolvedValueOnce(false);
    pluginState.manager = { ensureWorkspace } as unknown as BtrfsManager;
    try {
      const r = await handleConfig("update", "workspace", "/new/path");
      expect(r.isError).toBe(false);
      expect(r.text).toContain("Config updated: workspace = /new/path");
      expect(r.text).toContain("WARNING");
      expect(r.text).toContain("setup failed");
      expect(pluginState.resolvedConfig!.workspace).toBe("/new/path");
      expect(persistSpy).toHaveBeenCalledWith({ workspace: "/new/path" });
      if (failure === "throws") expect(r.text).toContain("daemon unavailable");

      const retry = await handleConfig("update", "workspace", "/new/path");
      expect(retry.isError).toBe(false);
      expect(retry.text).not.toContain("WARNING");
      expect(ensureWorkspace.mock.calls).toEqual([["/new/path"], ["/new/path"]]);
      expect(migrateSpy).toHaveBeenLastCalledWith("/new/path", "/new/path", []);
    } finally {
      pluginState.manager = origManager;
      migrateSpy.mockRestore();
      persistSpy.mockRestore();
    }
  });

  it("update workspace reports clean success when setup succeeds", async () => {
    const migrateSpy = vi.spyOn(CrontabManager, "migrate").mockResolvedValue([]);
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("");
    const origManager = pluginState.manager;
    pluginState.manager = { ensureWorkspace: vi.fn().mockResolvedValue(true) } as any;
    try {
      const r = await handleConfig("update", "workspace", "/new/path");
      expect(r.isError).toBe(false);
      expect(r.text).toContain("Config updated: workspace = /new/path");
      expect(r.text).not.toContain("WARNING");
    } finally {
      pluginState.manager = origManager;
      migrateSpy.mockRestore();
      persistSpy.mockRestore();
    }
  });

  it("update maxSnapshotsNum without value returns error", async () => {
    const r = await handleConfig("update", "maxSnapshotsNum");
    expect(r.isError).toBe(true);
  });

  it("update maxSnapshotsNum invalid returns error", async () => {
    const r = await handleConfig("update", "maxSnapshotsNum", "abc");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("positive integer");
  });

  it("update maxSnapshotsNum success", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "ok", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsNum", "7");
    expect(r.isError).toBe(false);
    expect(promisifiedMock.mock.calls[0][1]).toEqual([
      "config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", "7",
    ]);
  });

  it("update maxSnapshotsNum CLI failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "error";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleConfig("update", "maxSnapshotsNum", "10");
    expect(r.isError).toBe(true);
  });

  it("update maxSnapshotsNum unset", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "reset", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsNum", "unset");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("unset");
  });

  it("update maxSnapshotsNum unset failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "error";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleConfig("update", "maxSnapshotsNum", "unset");
    expect(r.isError).toBe(true);
  });

  it.each(["", "   "])("update maxSnapshotsNum blank value %j returns error", async (value) => {
    const r = await handleConfig("update", "maxSnapshotsNum", value);
    expect(r.isError).toBe(true);
    expect(promisifiedMock).not.toHaveBeenCalled();
  });

  it("update maxSnapshotsNum padded unset resets", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "reset", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsNum", "  unset  ");
    expect(r.isError).toBe(false);
    expect(promisifiedMock.mock.calls[0][1]).toEqual(["config", "-w", "/ws", "--format", "json", "--reset"]);
  });

  it.each(["", "   "])("update maxSnapshotsDuration blank value %j returns error", async (value) => {
    const r = await handleConfig("update", "maxSnapshotsDuration", value);
    expect(r.isError).toBe(true);
    expect(promisifiedMock).not.toHaveBeenCalled();
  });

  it("update maxSnapshotsDuration padded unset resets", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "reset", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsDuration", "  unset  ");
    expect(r.isError).toBe(false);
    expect(promisifiedMock.mock.calls[0][1]).toEqual(["config", "-w", "/ws", "--format", "json", "--reset"]);
  });

  it("update maxSnapshotsDuration without value returns error", async () => {
    const r = await handleConfig("update", "maxSnapshotsDuration");
    expect(r.isError).toBe(true);
  });

  it.each(["7", "+7", "0", " 7 ", "07"])("rejects unitless retention %j", async (value) => {
    promisifiedMock.mockResolvedValue({ stdout: "ok", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsDuration", value);
    expect(r.isError).toBe(true);
    expect(r.text).toContain("maxSnapshotsDuration");
    expect(r.text).toContain("s/m/h/d/w");
    expect(r.text).toContain("7d");
    expect(r.text).toContain("maxSnapshotsNum");
    expect(promisifiedMock).not.toHaveBeenCalled();
  });

  it("rejects a numeric retention value from the registered config tool", async () => {
    const registerTool = vi.fn<OpenClawPluginApi["registerTool"]>();
    registerTools({ registerTool } as unknown as OpenClawPluginApi);
    const tool = registerTool.mock.calls.find(([, options]) => options?.name === "ws-ckpt-config")?.[0];
    if (typeof tool !== "object") throw new Error("Expected a registered ws-ckpt-config tool");

    const result = await tool.execute("config-call", { action: "update", key: "maxSnapshotsDuration", value: 7 });
    expect(result.details).toEqual({ status: "failed" });
    expect(result.content).toEqual([{ type: "text", text: expect.stringContaining("requires a duration unit") }]);
    expect(promisifiedMock).not.toHaveBeenCalled();
  });

  it.each(["7d", "24h", "1s", "5m", "2w", "7D", " 7d "])("forwards retention duration %j", async (value) => {
    promisifiedMock.mockResolvedValue({ stdout: "ok", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsDuration", value);
    expect(r.isError).toBe(false);
    expect(promisifiedMock.mock.calls[0][1]).toEqual([
      "config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", value.trim(),
    ]);
  });

  it("update maxSnapshotsDuration unset", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "reset", stderr: "" });
    const r = await handleConfig("update", "maxSnapshotsDuration", "unset");
    expect(r.isError).toBe(false);
    expect(promisifiedMock.mock.calls[0][1]).toEqual(["config", "-w", "/ws", "--format", "json", "--reset"]);
  });

  it("update maxSnapshotsDuration unset failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "error";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleConfig("update", "maxSnapshotsDuration", "unset");
    expect(r.isError).toBe(true);
  });

  it("update maxSnapshotsDuration CLI failure", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "error";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleConfig("update", "maxSnapshotsDuration", "7d");
    expect(r.isError).toBe(true);
  });

  it("set alias works like update", async () => {
    const r = await handleConfig("set", "workspace");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("requires");
  });

  // --- view action ---
  it("view with daemon success (disabled policy)", async () => {
    const policyJson = JSON.stringify({
      schema: "ws-ckpt-policy/v1",
      effective: { is_disabled: true },
    });
    promisifiedMock.mockResolvedValue({ stdout: policyJson, stderr: "" });
    const r = await handleConfig("view");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("auto-cleanup disabled");
  });

  it("view with daemon success (count policy)", async () => {
    const policyJson = JSON.stringify({
      schema: "ws-ckpt-policy/v1",
      effective: {
        is_disabled: false,
        auto_cleanup_keep: { mode: "count", count: 5 },
      },
    });
    promisifiedMock.mockResolvedValue({ stdout: policyJson, stderr: "" });
    const r = await handleConfig("view");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("5");
  });

  it("view with daemon success (age policy)", async () => {
    const policyJson = JSON.stringify({
      schema: "ws-ckpt-policy/v1",
      effective: {
        is_disabled: false,
        auto_cleanup_keep: { mode: "age", raw: "7d" },
      },
    });
    promisifiedMock.mockResolvedValue({ stdout: policyJson, stderr: "" });
    const r = await handleConfig("view");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("7d");
  });

  it("view with daemon unreachable", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "daemon not running";
    promisifiedMock.mockRejectedValue(err);
    const r = await handleConfig("view");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("daemon unreachable");
  });

  it("view with unparseable daemon response", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "not json", stderr: "" });
    const r = await handleConfig("view");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("unparseable");
  });

  it("view default action", async () => {
    const policyJson = JSON.stringify({
      schema: "ws-ckpt-policy/v1",
      effective: { is_disabled: true },
    });
    promisifiedMock.mockResolvedValue({ stdout: policyJson, stderr: "" });
    const r = await handleConfig();
    expect(r.isError).toBe(false);
    expect(r.text).toContain("autoCheckpoint");
  });

  it("view with cronSchedules configured", async () => {
    pluginState.resolvedConfig = {
      workspace: "/ws",
      autoCheckpoint: false,
      cronSchedules: ["0 * * * *"],
    };
    const policyJson = JSON.stringify({
      schema: "ws-ckpt-policy/v1",
      effective: { is_disabled: true },
    });
    promisifiedMock.mockResolvedValue({ stdout: policyJson, stderr: "" });
    const r = await handleConfig("view");
    expect(r.isError).toBe(false);
    expect(r.text).toContain("0 * * * *");
  });

  it("cronSchedules no value returns error", async () => {
    const r = await handleConfig("update", "cronSchedules");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("requires a value");
  });

  it("cronSchedules no workspace returns error", async () => {
    pluginState.resolvedConfig = { workspace: "", autoCheckpoint: false };
    const r = await handleConfig("update", "cronSchedules", 'add "0 * * * *"');
    expect(r.isError).toBe(true);
    expect(r.text).toContain("No workspace");
  });

  it("cronSchedules add invalid returns error", async () => {
    const r = await handleConfig("update", "cronSchedules", "add bad");
    expect(r.isError).toBe(true);
    expect(r.text).toContain("Invalid cron");
  });

  it("cronSchedules add success", async () => {
    // Mock the persist and crontab functions
    const { persistConfig: origPersist } = await import("../persist.js");
    const { CrontabManager: origCron } = await import("../cron.js");
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("");
    const syncSpy = vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(true);

    const r = await handleConfig("update", "cronSchedules", 'add "0 * * * *"');
    expect(r.isError).toBe(false);
    expect(r.text).toContain("0 * * * *");

    persistSpy.mockRestore();
    syncSpy.mockRestore();
  });

  it("cronSchedules sync failure shows warning", async () => {
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("");
    const syncSpy = vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(false);

    const r = await handleConfig("update", "cronSchedules", 'add "0 * * * *"');
    expect(r.isError).toBe(false);
    expect(r.text).toContain("WARNING");
    expect(r.text).toContain("Failed to sync");

    persistSpy.mockRestore();
    syncSpy.mockRestore();
  });

  it("cronSchedules persist failure shows warning", async () => {
    const persistSpy = vi.spyOn(await import("../persist.js"), "persistConfig").mockReturnValue("disk full");
    const syncSpy = vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(true);

    const r = await handleConfig("update", "cronSchedules", 'add "0 * * * *"');
    expect(r.isError).toBe(false);
    expect(r.text).toContain("WARNING");
    expect(r.text).toContain("disk full");

    persistSpy.mockRestore();
    syncSpy.mockRestore();
  });
});

// ---------------------------------------------------------------------------
// handleRollback — numAncestors validation
// ---------------------------------------------------------------------------

describe("handleRollback — numAncestors", () => {
  let origManager: typeof pluginState.manager;
  let origReady: typeof pluginState.environmentReady;
  let origConfig: typeof pluginState.resolvedConfig;
  let mockManager: any;

  beforeEach(() => {
    vi.clearAllMocks();
    origManager = pluginState.manager;
    origReady = pluginState.environmentReady;
    origConfig = pluginState.resolvedConfig;

    mockManager = {
      rollback: vi.fn(),
      getWorkspacePath: vi.fn().mockReturnValue("/ws"),
    };
    pluginState.manager = mockManager as unknown as BtrfsManager;
    pluginState.environmentReady = true;
    pluginState.resolvedConfig = { workspace: "/ws", autoCheckpoint: false };
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
  });

  it("both target and numAncestors returns error", async () => {
    const r = await handleRollback("snap1", undefined, 2);
    expect(r.isError).toBe(true);
    expect(r.text).toContain("mutually exclusive");
  });

  it.each(["", "   ", "\t", "true", 0, null])("rejects invalid preview %j before rollback", async (preview) => {
    mockManager.rollback.mockResolvedValue({ success: true, message: "rolled back" });
    const result = await handleRollback("snap1", undefined, undefined, preview as unknown as boolean);
    expect(result).toEqual({ text: "'preview' must be a boolean", isError: true });
    expect(mockManager.getWorkspacePath).not.toHaveBeenCalled();
    expect(mockManager.rollback).not.toHaveBeenCalled();
    expect(promisifiedMock).not.toHaveBeenCalled();
  });

  describe.each([
    { workspace: undefined, preview: false },
    { workspace: undefined, preview: true },
    { workspace: "/explicit", preview: false },
    { workspace: "/explicit", preview: true },
  ])("workspace=$workspace preview=$preview", ({ workspace, preview }) => {
    it.each([
      1.5, 2.9, true, false, "2", "2.0", null, {}, [], NaN, Infinity, -Infinity, 0, -1,
    ].map((numAncestors) => ({ numAncestors })))(
      "rejects invalid depth $numAncestors without invoking rollback",
      async ({ numAncestors }) => {
        const r = await handleRollback(undefined, workspace, numAncestors as number, preview);
        expect(r).toEqual({ text: "'numAncestors' must be an integer >= 1", isError: true });
        expect(mockManager.getWorkspacePath).not.toHaveBeenCalled();
        expect(mockManager.rollback).not.toHaveBeenCalled();
        expect(promisifiedMock).not.toHaveBeenCalled();
      },
    );
  });

  it("no workspace returns error", async () => {
    pluginState.resolvedConfig = { workspace: "", autoCheckpoint: false };
    const r = await handleRollback(undefined, undefined, 2);
    expect(r.isError).toBe(true);
    expect(r.text).toContain("No workspace");
  });

  it.each([1, 2, 10])("passes integer depth %i unchanged to the manager", async (numAncestors) => {
    mockManager.rollback.mockResolvedValue({
      success: true,
      message: "Rolled back",
    });
    for (const preview of [false, true]) {
      const r = await handleRollback(undefined, undefined, numAncestors, preview);
      expect(r.isError).toBe(false);
      expect(mockManager.rollback).toHaveBeenLastCalledWith(undefined, numAncestors, preview);
    }
  });
  it("update workspace rejects line breaks", async () => {
    const migrateSpy = vi.spyOn(CrontabManager, "migrate").mockResolvedValue([]);
    const r = await handleConfig(
      "update",
      "workspace",
      "/tmp/legit\n* * * * * touch /tmp/pwned",
    );
    expect(r.isError).toBe(true);
    expect(r.text).toContain("single-line");
    expect(pluginState.resolvedConfig!.workspace).toBe("/ws");
    expect(migrateSpy).not.toHaveBeenCalled();
    migrateSpy.mockRestore();
  });
});

describe("handlers — stale read completion checks", () => {
  type Deferred<T> = {
    promise: Promise<T>;
    resolve: (value: T) => void;
    reject: (error: unknown) => void;
  };
  type CmdOut = { exitCode: number; stdout: string; stderr: string };

  function deferred<T>(): Deferred<T> {
    let resolve!: (value: T) => void;
    let reject!: (error: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  function ok(stdout = ""): CmdOut {
    return { exitCode: 0, stdout, stderr: "" };
  }

  let origManager: typeof pluginState.manager;
  let origReady: typeof pluginState.environmentReady;
  let origConfig: typeof pluginState.resolvedConfig;
  let origWorkspaceSetup: typeof pluginState.workspaceSetup;
  let origRegistrationSetup: typeof pluginState.registrationSetup;

  beforeEach(() => {
    vi.clearAllMocks();
    origManager = pluginState.manager;
    origReady = pluginState.environmentReady;
    origConfig = pluginState.resolvedConfig;
    origWorkspaceSetup = pluginState.workspaceSetup;
    origRegistrationSetup = pluginState.registrationSetup;
    pluginState.workspaceSetup = null;
    pluginState.registrationSetup = null;
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
    pluginState.workspaceSetup = origWorkspaceSetup;
    pluginState.registrationSetup = origRegistrationSetup;
  });

  async function setupManagerFor(workspace: string) {
    const cfg = { workspace, autoCheckpoint: false };
    const manager = new BtrfsManager(cfg);
    const exec = (manager as any).executor;
    let holdReads = false;
    const held: {
      diff?: Deferred<CmdOut>;
      status?: Deferred<CmdOut>;
      list?: Deferred<CmdOut>;
    } = {};

    exec.init = vi.fn().mockResolvedValue(ok("init ok"));
    exec.status = vi.fn().mockImplementation((ws?: string) => {
      if (holdReads && ws === workspace && !held.status) {
        held.status = deferred<CmdOut>();
        return held.status.promise;
      }
      return Promise.resolve(ok(`status:${ws ?? "none"}`));
    });
    exec.diff = vi.fn().mockImplementation((ws: string) => {
      if (holdReads && ws === workspace && !held.diff) {
        held.diff = deferred<CmdOut>();
        return held.diff.promise;
      }
      return Promise.resolve(ok(`diff:${ws}`));
    });
    exec.list = vi.fn().mockImplementation((ws: string) => {
      if (holdReads && ws === workspace && !held.list) {
        held.list = deferred<CmdOut>();
        return held.list.promise;
      }
      return Promise.resolve(ok("[]"));
    });

    expect(await manager.initialize(workspace)).toBe(true);
    pluginState.manager = manager;
    pluginState.environmentReady = true;
    pluginState.resolvedConfig = { ...cfg };
    holdReads = true;

    return {
      manager,
      held,
      releaseReads: () => {
        held.diff!.resolve(ok("diff-from-A"));
        held.status!.resolve(ok("status-from-A"));
        held.list!.resolve(
          ok(JSON.stringify([{ snapshot: "snap-from-A", createdAt: "2026-01-01T00:00:00Z" }])),
        );
      },
    };
  }

  it("discards stale diff, status, and list replies after switching A -> B", async () => {
    const { manager, releaseReads } = await setupManagerFor("/ws-a");

    const diffP = handleDiff("base", "tip");
    const statusP = handleStatus();
    const listP = handleListCheckpoints();
    await Promise.resolve();

    pluginState.resolvedConfig = { workspace: "/ws-b", autoCheckpoint: false };
    expect(await manager.initialize("/ws-b")).toBe(true);
    releaseReads();

    const [diffRes, statusRes, listRes] = await Promise.all([diffP, statusP, listP]);
    for (const res of [diffRes, statusRes, listRes]) {
      expect(res.isError).toBe(true);
      expect(res.text.toLowerCase()).toContain("retry");
      expect(res.text).not.toContain("from-A");
    }
  });

  it("discards stale diff, status, and list replies after switching A -> B -> A", async () => {
    const { manager, releaseReads } = await setupManagerFor("/ws-a");

    const diffP = handleDiff("base", "tip");
    const statusP = handleStatus();
    const listP = handleListCheckpoints();
    await Promise.resolve();

    pluginState.resolvedConfig = { workspace: "/ws-b", autoCheckpoint: false };
    expect(await manager.initialize("/ws-b")).toBe(true);
    pluginState.resolvedConfig = { workspace: "/ws-a", autoCheckpoint: false };
    expect(await manager.initialize("/ws-a")).toBe(true);
    releaseReads();

    const [diffRes, statusRes, listRes] = await Promise.all([diffP, statusP, listP]);
    for (const res of [diffRes, statusRes, listRes]) {
      expect(res.isError).toBe(true);
      expect(res.text.toLowerCase()).toContain("retry");
      expect(res.text).not.toContain("from-A");
    }
  });

  it("discards stale diff, status, and list replies when config changes and setup is pending before rebind", async () => {
    const { releaseReads } = await setupManagerFor("/ws-a");

    const diffP = handleDiff("base", "tip");
    const statusP = handleStatus();
    const listP = handleListCheckpoints();
    await Promise.resolve();

    const finishSetup = beginWorkspaceSetup("config");
    pluginState.resolvedConfig = { workspace: "/ws-b", autoCheckpoint: false };
    releaseReads();

    const [diffRes, statusRes, listRes] = await Promise.all([diffP, statusP, listP]);
    finishSetup();
    for (const res of [diffRes, statusRes, listRes]) {
      expect(res.isError).toBe(true);
      expect(res.text.toLowerCase()).toContain("retry");
      expect(res.text).not.toContain("from-A");
    }
  });

  it("discards stale diff, status, and list replies when a new manager replaces the original at the same path", async () => {
    const { releaseReads } = await setupManagerFor("/ws-a");

    const diffP = handleDiff("base", "tip");
    const statusP = handleStatus();
    const listP = handleListCheckpoints();
    await Promise.resolve();

    const replacement = new BtrfsManager({ workspace: "/ws-a", autoCheckpoint: false });
    const replacementExec = (replacement as any).executor;
    replacementExec.init = vi.fn().mockResolvedValue(ok("init ok"));
    replacementExec.list = vi.fn().mockResolvedValue(ok("[]"));
    expect(await replacement.initialize("/ws-a")).toBe(true);
    pluginState.manager = replacement;
    releaseReads();

    const [diffRes, statusRes, listRes] = await Promise.all([diffP, statusP, listP]);
    for (const res of [diffRes, statusRes, listRes]) {
      expect(res.isError).toBe(true);
      expect(res.text.toLowerCase()).toContain("retry");
      expect(res.text).not.toContain("from-A");
    }
  });

  it("keeps valid diff, status, and list replies when binding is unchanged or after same-path refresh", async () => {
    const unchanged = await setupManagerFor("/ws-a");
    const uDiff = handleDiff("base", "tip");
    const uStatus = handleStatus();
    const uList = handleListCheckpoints();
    await Promise.resolve();
    unchanged.releaseReads();

    const [uDiffRes, uStatusRes, uListRes] = await Promise.all([uDiff, uStatus, uList]);
    expect(uDiffRes.isError).toBe(false);
    expect(uDiffRes.text).toContain("diff-from-A");
    expect(uStatusRes.isError).toBe(false);
    expect(uStatusRes.text).toContain("status-from-A");
    expect(uListRes.isError).toBe(false);
    expect(uListRes.text).toContain("snap-from-A");

    const refreshed = await setupManagerFor("/ws-a");
    const rDiff = handleDiff("base", "tip");
    const rStatus = handleStatus();
    const rList = handleListCheckpoints();
    await Promise.resolve();
    expect(await refreshed.manager.initialize("/ws-a")).toBe(true);
    refreshed.releaseReads();

    const [rDiffRes, rStatusRes, rListRes] = await Promise.all([rDiff, rStatus, rList]);
    expect(rDiffRes.isError).toBe(false);
    expect(rDiffRes.text).toContain("diff-from-A");
    expect(rStatusRes.isError).toBe(false);
    expect(rStatusRes.text).toContain("status-from-A");
    expect(rListRes.isError).toBe(false);
    expect(rListRes.text).toContain("snap-from-A");

    const ensured = await setupManagerFor("/ws-a");
    const eDiff = handleDiff("base", "tip");
    const eStatus = handleStatus();
    const eList = handleListCheckpoints();
    await Promise.resolve();
    expect(await ensured.manager.ensureWorkspace("/ws-a")).toBe(true);
    ensured.releaseReads();

    const [eDiffRes, eStatusRes, eListRes] = await Promise.all([eDiff, eStatus, eList]);
    expect(eDiffRes.isError).toBe(false);
    expect(eDiffRes.text).toContain("diff-from-A");
    expect(eStatusRes.isError).toBe(false);
    expect(eStatusRes.text).toContain("status-from-A");
    expect(eListRes.isError).toBe(false);
    expect(eListRes.text).toContain("snap-from-A");
  });

  it("replaces stale failure replies from A with a retry error after workspace change", async () => {
    const { manager, held } = await setupManagerFor("/ws-a");

    const diffP = handleDiff("base", "tip");
    const statusP = handleStatus();
    const listP = handleListCheckpoints();
    await Promise.resolve();

    pluginState.resolvedConfig = { workspace: "/ws-b", autoCheckpoint: false };
    expect(await manager.initialize("/ws-b")).toBe(true);
    held.diff!.resolve({ exitCode: 1, stdout: "", stderr: "stale diff failure from A" });
    held.status!.resolve({ exitCode: 1, stdout: "", stderr: "stale status failure from A" });
    held.list!.resolve({ exitCode: 1, stdout: "", stderr: "stale list failure from A" });

    const [diffRes, statusRes, listRes] = await Promise.all([diffP, statusP, listP]);
    for (const res of [diffRes, statusRes, listRes]) {
      expect(res.isError).toBe(true);
      expect(res.text.toLowerCase()).toContain("retry");
      expect(res.text).not.toContain("from A");
    }
  });
});
