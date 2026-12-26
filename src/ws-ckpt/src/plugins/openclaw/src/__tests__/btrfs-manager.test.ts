import { describe, it, expect, vi, beforeEach } from "vitest";
import { mapErrorToLLMMessage, BtrfsManager } from "../btrfs-manager.js";
import type { PluginConfig, CommandOutput } from "../types.js";

// ---------------------------------------------------------------------------
// mapErrorToLLMMessage
// ---------------------------------------------------------------------------

describe("mapErrorToLLMMessage", () => {
  it("already exists with id", () => {
    expect(mapErrorToLLMMessage("already exists", { id: "s1" })).toContain("s1");
  });

  it("already exists without id", () => {
    expect(mapErrorToLLMMessage("already exists")).toContain("unknown");
  });

  it("active write", () => {
    expect(mapErrorToLLMMessage("active write")).toContain("retry");
  });

  it("write operations", () => {
    expect(mapErrorToLLMMessage("write operations")).toContain("retry");
  });

  it("insufficient disk", () => {
    expect(mapErrorToLLMMessage("Insufficient disk space")).toContain("disk space");
  });

  it("insufficient lowercase", () => {
    expect(mapErrorToLLMMessage("insufficient")).toContain("disk space");
  });

  it("cwd scan failed", () => {
    const msg = mapErrorToLLMMessage("cwd scan failed");
    expect(msg).toContain("retryable");
  });

  it.each(["UnsupportedWorkspacePath", "InternalError"])(
    "classifies %s path encoding failures before generic filename substrings",
    (code) => {
      const token = String.raw`./snap/timeout-insufficient\\377`;
      const stderr = `\x1b[31mError [${code}]: rename destination cannot be represented as UTF-8: "${token}"\x1b[0m`;
      const msg = mapErrorToLLMMessage(stderr);
      expect(msg).toContain("NOT retryable until the filename is fixed");
      expect(msg).toContain("rename destination");
      expect(msg).toContain(token);
      expect(msg).not.toContain("\x1b");
    },
  );

  it("have cwd inside workspace", () => {
    const msg = mapErrorToLLMMessage("have cwd inside workspace");
    expect(msg).toContain("NOT retryable");
  });

  it("daemon is not running", () => {
    expect(mapErrorToLLMMessage("daemon is not running")).toContain("not responding");
  });

  it("daemon is starting up", () => {
    expect(mapErrorToLLMMessage("daemon is starting up")).toContain("not responding");
  });

  it("snapshot not found with id", () => {
    const msg = mapErrorToLLMMessage("Snapshot not found", { id: "abc" });
    expect(msg).toContain("abc");
  });

  it("workspace not found", () => {
    expect(mapErrorToLLMMessage("Workspace not found")).toContain("not found");
  });

  it("strips ANSI for generic errors", () => {
    const msg = mapErrorToLLMMessage("\x1b[31mred error\x1b[0m");
    expect(msg).toBe("red error");
  });

  it("structured snapshot not found keeps ids containing keywords", () => {
    const cases = [
      ["Error [SnapshotNotFound]: snapshot not found: timeout-fix", "Snapshot 'timeout-fix' not found."],
      ["snapshot not found: active write", "Snapshot 'active write' not found."],
      ["snapshot not found in ws1: already exists", "Snapshot 'already exists' not found."],
      [
        "\x1b[31mError [SnapshotNotFound]: snapshot not found: workspace-timeout\x1b[0m",
        "Snapshot 'workspace-timeout' not found.",
      ],
    ];
    for (const [stderr, expected] of cases) {
      const msg = mapErrorToLLMMessage(stderr);
      expect(msg).toContain(expected);
      expect(msg).not.toContain("\x1b");
      expect(msg).not.toContain("timed out");
    }
  });

  it("structured workspace not found takes priority over keyword heuristics", () => {
    const cases = [
      "Error [WorkspaceNotFound]: workspace not found: /tmp/snapshot-timeout",
      "workspace not found: /tmp/already exists",
      "Error [WorkspaceNotFound]: not found",
      "list failed [WorkspaceNotFound]: workspace not found: /tmp/active write",
    ];
    for (const stderr of cases) {
      const msg = mapErrorToLLMMessage(stderr);
      expect(msg).toContain("Workspace not found.");
      expect(msg).not.toContain("Snapshot");
      expect(msg).not.toContain("timed out");
    }
  });

  it("typed snapshot not found without detail falls back to context id", () => {
    for (const stderr of [
      "Error [SnapshotNotFound]: snapshot not found",
      "Error [SnapshotNotFound]: not found",
    ]) {
      const msg = mapErrorToLLMMessage(stderr, { id: "ctx-snap" });
      expect(msg).toContain("Snapshot 'ctx-snap' not found.");
    }
  });

  it("structured not found errors strip ANSI before matching", () => {
    const msg = mapErrorToLLMMessage(
      "\x1b[31mError [WorkspaceNotFound]: workspace not found: /tmp/snapshot\x1b[0m",
    );
    expect(msg).toContain("Workspace not found.");
    expect(msg).not.toContain("\x1b");
  });

  it("typed snapshot not found variants keep their actionable diagnostic", () => {
    const cases = [
      "Error [SnapshotNotFound]: ambiguous snapshot prefix 'snap': 2 matches",
      "Error [SnapshotNotFound]: Snapshot 'snap1' is unavailable: subvolume is missing",
      "Error [SnapshotNotFound]: snapshot 'snap1' matches in multiple workspaces, please specify --workspace/-w",
      "Error [SnapshotNotFound]: snapshot subvolume is missing: snap1; record removed",
      "Error [SnapshotNotFound]: no head set — no lineage available, use --snapshot instead",
      "Error [SnapshotNotFound]: lineage chain broken at depth 2 (parent_id is None)",
      "Error [SnapshotNotFound]: parent snapshot 'snap1' not found in index",
      "Error [SnapshotNotFound]: lineage cycle detected at snapshot 'snap1'",
    ];
    for (const stderr of cases) {
      const msg = mapErrorToLLMMessage(stderr, { id: "ancestors=5" });
      expect(msg).toContain(stderr.replace("Error [SnapshotNotFound]: ", ""));
      expect(msg).not.toContain("Snapshot 'ancestors=5' not found.");
      expect(msg).not.toContain("Snapshot 'unknown' not found.");
    }
  });

  it("typed snapshot not found variants strip ANSI before returning the diagnostic", () => {
    const msg = mapErrorToLLMMessage(
      "\x1b[31mError [SnapshotNotFound]: ambiguous snapshot prefix 'snap': 2 matches\x1b[0m",
    );
    expect(msg).toContain("ambiguous snapshot prefix 'snap': 2 matches");
    expect(msg).not.toContain("\x1b");
  });

  it("typed workspace not found wins over an untyped snapshot pattern in the path", () => {
    const msg = mapErrorToLLMMessage(
      "Error [WorkspaceNotFound]: workspace not found: /tmp/snapshot not found: ws",
    );
    expect(msg).toContain("Workspace not found.");
    expect(msg).not.toContain("Snapshot");
  });
});

// ---------------------------------------------------------------------------
// BtrfsManager — unit tests
// ---------------------------------------------------------------------------

describe("BtrfsManager", () => {
  const cfg: PluginConfig = { workspace: "/ws", autoCheckpoint: false };

  it("getWorkspacePath is null before init", () => {
    const mgr = new BtrfsManager(cfg);
    expect(mgr.getWorkspacePath()).toBeNull();
  });

  it("getStore returns SnapshotStore", () => {
    const mgr = new BtrfsManager(cfg);
    expect(mgr.getStore()).toBeDefined();
    expect(mgr.getStore().count).toBe(0);
  });

  it("updateConfig", () => {
    const mgr = new BtrfsManager(cfg);
    mgr.updateConfig({ workspace: "/new", autoCheckpoint: true });
  });

  it("createCheckpoint fails when not initialized", async () => {
    const mgr = new BtrfsManager(cfg);
    const r = await mgr.createCheckpoint({ id: "test" });
    expect(r.success).toBe(false);
    expect(r.message).toContain("not initialized");
  });

  it("rollback fails when not initialized", async () => {
    const mgr = new BtrfsManager(cfg);
    const r = await mgr.rollback("snap1");
    expect(r.success).toBe(false);
    expect(r.message).toContain("not initialized");
  });

  it("listCheckpoints returns empty when not initialized", async () => {
    const mgr = new BtrfsManager(cfg);
    const list = await mgr.listCheckpoints();
    expect(list).toEqual([]);
  });

  it("hasChanges returns false when not initialized", async () => {
    const mgr = new BtrfsManager(cfg);
    expect(await mgr.hasChanges("a", "b")).toBe(false);
  });

  it("execDiffRaw fails when not initialized", async () => {
    const mgr = new BtrfsManager(cfg);
    const r = await mgr.execDiffRaw("a", "b");
    expect(r.success).toBe(false);
    expect(r.text).toContain("not initialized");
  });

  it("cleanup fails when not initialized", async () => {
    const mgr = new BtrfsManager(cfg);
    const r = await mgr.cleanup();
    expect(r.success).toBe(false);
    expect(r.message).toContain("not initialized");
  });

  it("getStatus succeeds even without init", async () => {
    const mgr = new BtrfsManager(cfg);
    // getStatus doesn't require workspacePath, uses optional
    const r = await mgr.getStatus();
    // Will fail because CLI isn't available, but shouldn't throw
    expect(r).toBeDefined();
    expect(typeof r.success).toBe("boolean");
  });
});

// ---------------------------------------------------------------------------
// BtrfsManager with mocked executor
// ---------------------------------------------------------------------------

describe("BtrfsManager with mocked executor", () => {
  const cfg: PluginConfig = { workspace: "/ws", autoCheckpoint: false };

  function ok(stdout = ""): CommandOutput {
    return { exitCode: 0, stdout, stderr: "" };
  }
  function fail(stderr: string): CommandOutput {
    return { exitCode: 1, stdout: "", stderr };
  }

  it("initialize sets workspacePath on success", async () => {
    const mgr = new BtrfsManager(cfg);
    // Mock the executor's init and list
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok("init ok"));
    exec.list = vi.fn().mockResolvedValue(ok("[]"));

    const ok2 = await mgr.initialize("/test/ws");
    expect(ok2).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/test/ws");
  });

  it("initialize handles AlreadyInitialized", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(fail("AlreadyInitialized"));
    exec.list = vi.fn().mockResolvedValue(ok("[]"));

    const ok2 = await mgr.initialize("/ws");
    expect(ok2).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/ws");
  });

  it("initialize returns false on real failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(fail("permission denied"));

    const r = await mgr.initialize("/ws");
    expect(r).toBe(false);
  });

  const warning = "Empty workspace, no snapshot created.";
  function created(id: string): CommandOutput {
    return ok(JSON.stringify({
      schema: "ws-ckpt.checkpoint.v1", status: "succeeded", created: true, snapshot_id: id, elapsed_secs: 0.1234,
    }));
  }

  it.each(["snap1", warning, "周报 " + warning + " 备份"])("caches a confirmed checkpoint %s", async (id) => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.checkpoint = vi.fn().mockResolvedValue({ ...created(id), stderr: warning });
    const r = await mgr.createCheckpoint({ id, message: "test" });
    expect(r).toMatchObject({ success: true, snapshot: id });
    expect(r.message).toContain("(Completed in 0.123s)");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual([id]);
  });

  it("leaves the cache untouched on a lost reply or invalid success", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");
    const lost = JSON.stringify({
      schema: "ws-ckpt.checkpoint.v1", status: "unknown", created: null, code: "IpcError", message: "timeout",
    });
    exec.checkpoint = vi.fn()
      .mockResolvedValueOnce(created("before"))
      .mockResolvedValueOnce({ exitCode: 1, stdout: lost, stderr: "generic exit" })
      .mockResolvedValueOnce(ok("not JSON"))
      .mockResolvedValueOnce(created("different"));
    await mgr.createCheckpoint({ id: "before" });
    const result = await mgr.createCheckpoint({ id: "lost" });
    expect(result.success).toBe(false);
    expect(result.skipped).not.toBe(true);
    expect(result.message).toMatch(/unknown.*ws-ckpt list.*retry/i);
    expect((await mgr.createCheckpoint({ id: "invalid" })).success).toBe(false);
    expect((await mgr.createCheckpoint({ id: "requested" })).success).toBe(false);
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["before"]);
  });

  it("createCheckpoint handles error exit", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.checkpoint = vi.fn().mockResolvedValue(fail("already exists"));
    const r = await mgr.createCheckpoint({ id: "dup" });
    expect(r.success).toBe(false);
  });

  it("createCheckpoint detects skipped (empty workspace)", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.checkpoint = vi.fn().mockResolvedValue(ok(JSON.stringify({
      schema: "ws-ckpt.checkpoint.v1", status: "skipped", created: false, reason: "No files to save",
    })));
    const r = await mgr.createCheckpoint({ id: "s1" });
    expect(r.success).toBe(true);
    expect(r.skipped).toBe(true);
    expect(r.reason).toBe("No files to save");
    expect(mgr.getStore().getAll()).toHaveLength(0);
  });

  it("createCheckpoint handles exception", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.checkpoint = vi.fn().mockRejectedValue(new Error("boom"));
    const r = await mgr.createCheckpoint({ id: "s1" });
    expect(r.success).toBe(false);
    expect(r.message).toContain("boom");
  });

  it("createCheckpoint with metadata", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.checkpoint = vi.fn().mockResolvedValue(created("s1"));
    const r = await mgr.createCheckpoint({
      id: "s1",
      message: "m",
      metadata: '{"a":1}',
    });
    expect(r.success).toBe(true);
    expect(mgr.getStore().count).toBe(1);
  });

  it("keeps a generated snapshot ID stable across an asynchronous checkpoint", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");
    const clock = vi.spyOn(Date, "now").mockReturnValue(1000);
    exec.checkpoint = vi.fn().mockImplementation(async () => {
      clock.mockReturnValue(2000);
      return created("snap-1000");
    });
    try {
      const result = await mgr.createCheckpoint();
      expect(exec.checkpoint).toHaveBeenCalledWith("/ws", "snap-1000", {
        message: undefined,
        metadata: undefined,
      });
      expect(result.snapshot).toBe("snap-1000");
      expect(result.message).toContain("snap-1000");
      expect(mgr.getStore().getAll()[0].snapshot).toBe("snap-1000");
    } finally {
      clock.mockRestore();
    }
  });

  it("createCheckpoint with invalid metadata JSON", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.checkpoint = vi.fn().mockResolvedValue(created("s1"));
    const r = await mgr.createCheckpoint({ id: "s1", metadata: "not-json" });
    expect(r.success).toBe(true);
  });

  it("rollback success", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.rollback = vi.fn().mockResolvedValue(ok("rolled back"));
    const r = await mgr.rollback("snap1");
    expect(r.success).toBe(true);
    expect(r.target).toBe("snap1");
  });

  it("rollback preview returns diff without refreshing cache", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");
    exec.list.mockClear();

    exec.rollback = vi.fn().mockResolvedValue(ok("\u001b[1mRollback preview\u001b[0m\nM  file.txt"));
    const r = await mgr.rollback("snap1", undefined, true);
    expect(r.success).toBe(true);
    expect(r.message).toContain("M  file.txt");
    expect(exec.rollback).toHaveBeenCalledWith("/ws", "snap1", undefined, true);
    expect(exec.list).not.toHaveBeenCalled();
  });

  it("rollback failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.rollback = vi.fn().mockResolvedValue(fail("Snapshot not found"));
    const r = await mgr.rollback("bad");
    expect(r.success).toBe(false);
  });

  it.each(["diff", "preview"])("reports non-retryable %s path failures to tools", async (operation) => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");
    const diagnostic = String.raw`Error [UnsupportedWorkspacePath]: mkfile path cannot be represented as UTF-8: "./snap/bad\\377"`;
    exec.diff = vi.fn().mockResolvedValue(fail(diagnostic));
    exec.rollback = vi.fn().mockResolvedValue(fail(diagnostic));
    const result = operation === "diff"
      ? await mgr.execDiffRaw("snap1")
      : await mgr.rollback("snap1", undefined, true);
    expect(result.success).toBe(false);
    const message = "text" in result ? result.text : result.message;
    expect(message).toContain("NOT retryable until the filename is fixed");
    expect(message).toContain(diagnostic);
  });

  it("rollback exception", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.rollback = vi.fn().mockRejectedValue(new Error("kaboom"));
    const r = await mgr.rollback("snap1");
    expect(r.success).toBe(false);
    expect(r.message).toContain("kaboom");
  });

  it("listCheckpoints parses JSON", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(
      ok(
        JSON.stringify([
          { snapshot: "s1", meta: { created_at: "2024-01-01T00:00:00Z", message: "m" } },
        ]),
      ),
    );
    await mgr.initialize("/ws");

    const list = await mgr.listCheckpoints();
    expect(list).toHaveLength(1);
    expect(list[0].snapshot).toBe("s1");
  });

  it("preserves snapshot flags and prefers nested false over legacy true", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok(JSON.stringify([
      { id: "daily", missing: true, meta: { missing: false, pinned: true } },
      { id: "brief", detail: "summary", meta: { missing: true, pinned: false } },
      { id: "legacy", missing: true, pinned: true },
      { id: "unknown", pinned: "false" },
    ])));
    await mgr.initialize("/ws");
    const list = await mgr.listCheckpoints();
    expect(list).toHaveLength(4);
    const flags = Object.fromEntries(
      list.map(({ snapshot, missing, pinned }) => [snapshot, [missing, pinned]]),
    );
    expect(flags).toStrictEqual({
      daily: [false, true],
      brief: [true, false],
      legacy: [true, true],
      unknown: [undefined, undefined],
    });
  });

  it("listCheckpoints preserves summary markers", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(
      ok(
        JSON.stringify([
          {
            id: "s-large",
            workspace: "/ws",
            meta: {
              created_at: "2024-01-01T00:00:00Z",
              pinned: true,
              missing: false,
            },
            detail: "summary",
            omitted_fields: ["message", "metadata"],
          },
        ]),
      ),
    );
    await mgr.initialize("/ws");

    const list = await mgr.listCheckpoints();
    expect(list).toEqual([
      expect.objectContaining({
        snapshot: "s-large",
        createdAt: "2024-01-01T00:00:00Z",
        message: undefined,
        metadata: undefined,
        detail: "summary",
        omittedFields: ["message", "metadata"],
      }),
    ]);
  });

  it("listCheckpoints surfaces CLI failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn()
      .mockResolvedValueOnce(ok("[]"))  // init
      .mockResolvedValueOnce(fail("err"));  // listCheckpoints
    await mgr.initialize("/ws");

    await expect(mgr.listCheckpoints()).rejects.toThrow("Failed to list checkpoints");
  });

  it("listCheckpoints does not return stale cache after CLI failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi
      .fn()
      .mockResolvedValueOnce(
        ok(JSON.stringify([{ id: "cached", meta: { created_at: "2024-01-01T00:00:00Z" } }])),
      )
      .mockResolvedValueOnce(fail("later page failed"));
    await mgr.initialize("/ws");

    expect((mgr as any).store.getAll()[0]?.snapshot).toBe("cached");
    await expect(mgr.listCheckpoints()).rejects.toThrow("Failed to list checkpoints");
  });

  it("listCheckpoints surfaces exception", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn()
      .mockResolvedValueOnce(ok("[]"))
      .mockRejectedValueOnce(new Error("fail"));
    await mgr.initialize("/ws");

    await expect(mgr.listCheckpoints()).rejects.toThrow("Failed to list checkpoints: fail");
  });

  it("execDiffRaw success", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockResolvedValue(ok("file.txt changed"));
    const r = await mgr.execDiffRaw("a", "b");
    expect(r.success).toBe(true);
    expect(r.text).toContain("file.txt");
  });

  it("execDiffRaw no changes", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockResolvedValue(ok(""));
    const r = await mgr.execDiffRaw("a", "b");
    expect(r.success).toBe(true);
    expect(r.text).toContain("No changes");
  });

  it("execDiffRaw failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockResolvedValue(fail("error"));
    const r = await mgr.execDiffRaw("a", "b");
    expect(r.success).toBe(false);
  });

  it("execDiffRaw exception", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockRejectedValue(new Error("err"));
    const r = await mgr.execDiffRaw("a", "b");
    expect(r.success).toBe(false);
  });

  it("hasChanges true when changes exist", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockResolvedValue(ok("file.txt modified"));
    expect(await mgr.hasChanges("a", "b")).toBe(true);
  });

  it("hasChanges false when no differences", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockResolvedValue(ok("No differences found."));
    expect(await mgr.hasChanges("a", "b")).toBe(false);
  });

  it("hasChanges true on failure (fail-closed)", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockResolvedValue(fail("error"));
    expect(await mgr.hasChanges("a", "b")).toBe(true);
  });

  it("hasChanges true on exception (fail-closed)", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.diff = vi.fn().mockRejectedValue(new Error("err"));
    expect(await mgr.hasChanges("a", "b")).toBe(true);
  });

  it("getStatus success", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn().mockResolvedValue(ok("daemon ok"));
    const r = await mgr.getStatus();
    expect(r.success).toBe(true);
    expect(r.daemonRunning).toBe(true);
  });

  it("getStatus failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn().mockResolvedValue(fail("daemon is not running"));
    const r = await mgr.getStatus();
    expect(r.success).toBe(false);
    expect(r.daemonRunning).toBe(false);
  });

  it("getStatus exception", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn().mockRejectedValue(new Error("err"));
    const r = await mgr.getStatus();
    expect(r.success).toBe(false);
  });

  it.each([
    ["✓ Cleaned up 2 snapshot(s):\n  - old-a\n  - old-b\n", 2],
    ["\x1b[32m✓ Cleaned up 12 snapshot(s):\x1b[0m\n  - old-a\n", 12],
    ["✓ No snapshots needed cleanup.\n", 0],
    ["cleaned", 0],
  ] as const)("reads the removal count from cleanup output %s", async (stdout, count) => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.list.mockClear();
    exec.cleanup = vi.fn().mockResolvedValue(ok(stdout));
    const r = await mgr.cleanup(5);
    expect(r).toEqual({ success: true, removedCount: count, remainingCount: 0, message: stdout });
    expect(exec.list).toHaveBeenCalledOnce();
  });

  it("cleanup failure", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.cleanup = vi.fn().mockResolvedValue(fail("error"));
    const r = await mgr.cleanup();
    expect(r.success).toBe(false);
    expect(r.removedCount).toBe(0);
  });

  it("cleanup exception", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    await mgr.initialize("/ws");

    exec.cleanup = vi.fn().mockRejectedValue(new Error("boom"));
    const r = await mgr.cleanup();
    expect(r.success).toBe(false);
    expect(r.message).toContain("boom");
  });

  it("ensureWorkspace when already initialized (status ok)", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn().mockResolvedValue(ok("ok"));
    exec.list = vi.fn().mockResolvedValue(ok("[]"));

    const r = await mgr.ensureWorkspace("/ws");
    expect(r).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/ws");
  });

  it("ensureWorkspace falls back to init when status fails", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn().mockResolvedValue(fail("not init"));
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));

    const r = await mgr.ensureWorkspace("/ws");
    expect(r).toBe(true);
  });

  it("parseSnapshotList rejects empty stdout", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(ok(""));
    await mgr.initialize("/ws");

    await expect(mgr.listCheckpoints()).rejects.toThrow("Invalid snapshot list JSON");
  });

  it("parseSnapshotList rejects invalid JSON", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn()
      .mockResolvedValueOnce(ok("[]"))  // init
      .mockResolvedValueOnce(ok("not json"));  // listCheckpoints
    await mgr.initialize("/ws");

    await expect(mgr.listCheckpoints()).rejects.toThrow("Invalid snapshot list JSON");
  });

  it("parseSnapshotList rejects non-array JSON", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn()
      .mockResolvedValueOnce(ok("[]"))
      .mockResolvedValueOnce(ok('{"not": "array"}'));
    await mgr.initialize("/ws");

    await expect(mgr.listCheckpoints()).rejects.toThrow("expected an array");
  });

  function listWith(snapshot: string): CommandOutput {
    return ok(JSON.stringify([{ snapshot, created_at: "2026-10-05T12:00:00Z" }]));
  }

  it("ensureWorkspace clears previous workspace and cache when switching fails", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = mgr["executor"];
    const failure = fail("setup failed");
    vi.spyOn(exec, "status").mockImplementation(async (workspace?: string) => (workspace === "/ws-a" ? ok() : failure));
    vi.spyOn(exec, "init").mockResolvedValue(failure);
    vi.spyOn(exec, "list").mockResolvedValue(listWith("previous"));
    const checkpoint = vi.spyOn(exec, "checkpoint").mockResolvedValue(ok());

    expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/ws-a");
    expect(mgr.getStore().count).toBe(1);

    expect(await mgr.ensureWorkspace("/ws-b")).toBe(false);
    expect(mgr.getWorkspacePath()).toBeNull();
    expect(mgr.getStore().count).toBe(0);
    const cp = await mgr.createCheckpoint({ id: "s1" });
    expect(cp.success).toBe(false);
    expect(checkpoint).not.toHaveBeenCalled();
  });

  it("retires the previous workspace during a switch and leaves an empty cache if listing fails", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn()
      .mockResolvedValueOnce(listWith("previous"))
      .mockResolvedValueOnce(fail("list unavailable"));
    await mgr.initialize("/ws-a");
    expect(mgr.getStore().count).toBe(1);

    const switching = mgr.initialize("/ws-b");
    expect(mgr.getWorkspacePath()).toBeNull();
    expect(mgr.getStore().count).toBe(0);
    expect(await switching).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/ws-b");
    expect(mgr.getStore().count).toBe(0);
    expect(exec.list).toHaveBeenLastCalledWith("/ws-b", "json");
  });

  it("keeps the newer workspace and cache when an older cross-workspace setup completes last", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishOlderInit!: (output: CommandOutput) => void;
    const olderInit = new Promise<CommandOutput>((resolve) => { finishOlderInit = resolve; });
    exec.init = vi.fn().mockReturnValueOnce(olderInit).mockResolvedValueOnce(ok());
    exec.list = vi.fn().mockResolvedValue(listWith("newer"));

    const older = mgr.initialize("/ws-a");
    expect(await mgr.initialize("/ws-b")).toBe(true);
    finishOlderInit(ok());
    expect(await older).toBe(false);
    expect(mgr.getWorkspacePath()).toBe("/ws-b");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["newer"]);
  });

  it("keeps the newer cache when an older switch's refresh completes last", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishList!: (output: CommandOutput) => void;
    const olderList = new Promise<CommandOutput>((resolve) => { finishList = resolve; });
    exec.status = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockReturnValueOnce(olderList).mockResolvedValueOnce(listWith("newer"));

    const older = mgr.ensureWorkspace("/ws-a");
    await Promise.resolve();
    expect(exec.list).toHaveBeenCalledWith("/ws-a", "json");
    expect(await mgr.ensureWorkspace("/ws-b")).toBe(true);
    finishList(listWith("older"));
    expect(await older).toBe(false);
    expect(mgr.getWorkspacePath()).toBe("/ws-b");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["newer"]);
  });

  it("does not fail concurrent same-path setup calls from unbound or bound states", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishFirstStatus!: (output: CommandOutput) => void;
    const firstStatus = new Promise<CommandOutput>((resolve) => { finishFirstStatus = resolve; });
    exec.status = vi.fn().mockReturnValueOnce(firstStatus).mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(listWith("s1"));

    // Concurrent same-path setup from initial unbound state
    const first = mgr.ensureWorkspace("/ws");
    const second = mgr.ensureWorkspace("/ws");
    expect(await second).toBe(true);
    finishFirstStatus(ok());
    expect(await first).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/ws");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["s1"]);

    // Concurrent same-path setup when already bound
    let finishThirdRefresh!: (output: CommandOutput) => void;
    const thirdRefresh = new Promise<CommandOutput>((resolve) => { finishThirdRefresh = resolve; });
    exec.list = vi.fn()
      .mockReturnValueOnce(thirdRefresh)
      .mockResolvedValueOnce(listWith("s2"));
    const third = mgr.ensureWorkspace("/ws");
    await Promise.resolve();
    expect(await mgr.ensureWorkspace("/ws")).toBe(true);
    finishThirdRefresh(listWith("stale"));
    expect(await third).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("/ws");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["s2"]);
  });

  it("preserves a newer list result when same-workspace setup refreshes last", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishRefresh!: (output: CommandOutput) => void;
    const refresh = new Promise<CommandOutput>((resolve) => { finishRefresh = resolve; });
    vi.spyOn(exec, "status").mockResolvedValue(ok());
    const list = vi.spyOn(exec, "list")
      .mockResolvedValueOnce(listWith("initial"))
      .mockReturnValueOnce(refresh)
      .mockResolvedValueOnce(listWith("latest"));

    expect(await mgr.ensureWorkspace("/ws")).toBe(true);
    const setup = mgr.ensureWorkspace("/ws");
    await Promise.resolve();
    expect(list).toHaveBeenCalledTimes(2);

    await mgr.listCheckpoints();
    finishRefresh(listWith("stale"));
    expect(await setup).toBe(true);
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["latest"]);
  });

  it("keeps in-flight checkpoint, list, rollback, and cleanup from polluting a newer workspace", async () => {
    // 1. In-flight createCheckpoint
    const mgr1 = new BtrfsManager(cfg);
    const exec1 = (mgr1 as any).executor;
    let finishCp!: (output: CommandOutput) => void;
    exec1.status = vi.fn().mockResolvedValue(ok());
    exec1.list = vi.fn().mockResolvedValueOnce(listWith("old")).mockResolvedValueOnce(listWith("new"));
    exec1.checkpoint = vi.fn().mockReturnValue(new Promise<CommandOutput>((r) => { finishCp = r; }));

    expect(await mgr1.ensureWorkspace("/ws-a")).toBe(true);
    const cp = mgr1.createCheckpoint({ id: "daily" });
    expect(await mgr1.ensureWorkspace("/ws-b")).toBe(true);
    finishCp(created("daily"));
    expect((await cp).success).toBe(true);
    expect(mgr1.getStore().getAll().map((item) => item.snapshot)).toEqual(["new"]);

    // 2. In-flight listCheckpoints rejects after workspace switch
    const mgr2 = new BtrfsManager(cfg);
    const exec2 = (mgr2 as any).executor;
    let finishList!: (output: CommandOutput) => void;
    exec2.status = vi.fn().mockResolvedValue(ok());
    exec2.list = vi.fn()
      .mockResolvedValueOnce(listWith("old"))
      .mockReturnValueOnce(new Promise<CommandOutput>((r) => { finishList = r; }))
      .mockResolvedValueOnce(listWith("new"));

    expect(await mgr2.ensureWorkspace("/ws-a")).toBe(true);
    const listing = mgr2.listCheckpoints();
    expect(await mgr2.ensureWorkspace("/ws-b")).toBe(true);
    finishList(listWith("stale-a"));
    await expect(listing).rejects.toThrow("Workspace changed while listing checkpoints");
    expect(mgr2.getStore().getAll().map((item) => item.snapshot)).toEqual(["new"]);

    // 3. In-flight rollback refresh does not overwrite new workspace cache
    const mgr3 = new BtrfsManager(cfg);
    const exec3 = (mgr3 as any).executor;
    let finishRollback!: (output: CommandOutput) => void;
    exec3.status = vi.fn().mockResolvedValue(ok());
    exec3.list = vi.fn().mockResolvedValueOnce(listWith("old")).mockResolvedValueOnce(listWith("new"));
    exec3.rollback = vi.fn().mockReturnValue(new Promise<CommandOutput>((r) => { finishRollback = r; }));

    expect(await mgr3.ensureWorkspace("/ws-a")).toBe(true);
    const rb = mgr3.rollback("old");
    expect(await mgr3.ensureWorkspace("/ws-b")).toBe(true);
    finishRollback(ok());
    expect((await rb).success).toBe(true);
    expect(mgr3.getStore().getAll().map((item) => item.snapshot)).toEqual(["new"]);

    // 4. In-flight cleanup refresh does not overwrite new workspace cache
    const mgr4 = new BtrfsManager(cfg);
    const exec4 = (mgr4 as any).executor;
    let finishCleanup!: (output: CommandOutput) => void;
    exec4.status = vi.fn().mockResolvedValue(ok());
    exec4.list = vi.fn().mockResolvedValueOnce(listWith("old")).mockResolvedValueOnce(listWith("new"));
    exec4.cleanup = vi.fn().mockReturnValue(new Promise<CommandOutput>((r) => { finishCleanup = r; }));

    expect(await mgr4.ensureWorkspace("/ws-a")).toBe(true);
    const cl = mgr4.cleanup(5);
    expect(await mgr4.ensureWorkspace("/ws-b")).toBe(true);
    finishCleanup(ok());
    expect((await cl).success).toBe(true);
    expect(mgr4.getStore().getAll().map((item) => item.snapshot)).toEqual(["new"]);
  });

  function pendingReads() {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishDiff!: (output: CommandOutput) => void;
    let finishStatus!: (output: CommandOutput) => void;
    let failDiff!: (error: Error) => void;
    let failStatus!: (error: Error) => void;
    exec.status = vi.fn()
      .mockResolvedValueOnce(ok())
      .mockReturnValueOnce(new Promise<CommandOutput>((resolve, reject) => { finishStatus = resolve; failStatus = reject; }))
      .mockResolvedValueOnce(ok());
    exec.list = vi.fn().mockResolvedValue(ok("[]"));
    exec.diff = vi.fn().mockReturnValue(new Promise<CommandOutput>((resolve, reject) => { finishDiff = resolve; failDiff = reject; }));
    return { mgr, finishDiff, finishStatus, failDiff, failStatus };
  }

  const staleDiff = { success: false, text: "Workspace changed while running diff. Retry with the intended workspace." };
  const staleStatus = { success: false, daemonRunning: false, message: "Workspace changed while checking status. Retry with the intended workspace." };

  it("discards in-flight diff and status replies after a workspace switch", async () => {
    const { mgr, finishDiff, finishStatus } = pendingReads();
    expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
    const diff = mgr.execDiffRaw("base", "tip");
    const status = mgr.getStatus();
    expect(await mgr.ensureWorkspace("/ws-b")).toBe(true);
    finishDiff(ok("stale diff from a"));
    finishStatus(ok("stale status from a"));
    expect(await diff).toEqual(staleDiff);
    expect(await status).toEqual(staleStatus);
  });

  it("keeps in-flight diff and status replies after a same-path refresh", async () => {
    const { mgr, finishDiff, finishStatus } = pendingReads();
    expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
    const diff = mgr.execDiffRaw("base", "tip");
    const status = mgr.getStatus();
    expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
    finishDiff(ok("fresh diff"));
    finishStatus(ok("fresh status"));
    expect(await diff).toEqual({ success: true, text: "fresh diff" });
    expect(await status).toEqual({ success: true, daemonRunning: true, message: "fresh status" });
  });

  it("discards in-flight diff and status errors after a workspace switch", async () => {
    const { mgr, failDiff, failStatus } = pendingReads();
    expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
    const diff = mgr.execDiffRaw("base", "tip");
    const status = mgr.getStatus();
    expect(await mgr.ensureWorkspace("/ws-b")).toBe(true);
    failDiff(new Error("old workspace gone"));
    failStatus(new Error("old workspace gone"));
    expect(await diff).toEqual(staleDiff);
    expect(await status).toEqual(staleStatus);
  });

  it("ensureWorkspace binds a registered bare workspace ID without calling init", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn().mockResolvedValue(ok("workspace registered"));
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn().mockResolvedValue(listWith("s1"));

    expect(await mgr.ensureWorkspace("ws-default")).toBe(true);
    expect(exec.status).toHaveBeenCalledWith("ws-default");
    expect(exec.init).not.toHaveBeenCalled();
    expect(mgr.getWorkspacePath()).toBe("ws-default");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["s1"]);
  });

  it.each([
    { label: "stderr", output: { exitCode: 1, stdout: "", stderr: "workspace not found" }, expected: "workspace not found" },
    { label: "stdout", output: { exitCode: 1, stdout: "status stdout error", stderr: "" }, expected: "status stdout error" },
    { label: "exit code", output: { exitCode: 2, stdout: "", stderr: "" }, expected: "exit 2" },
  ])(
    "ensureWorkspace does not fall back to init when bare workspace ID status fails ($label)",
    async ({ output, expected }) => {
      const mgr = new BtrfsManager(cfg);
      const exec = (mgr as any).executor;
      exec.status = vi.fn()
        .mockResolvedValueOnce(ok())
        .mockResolvedValueOnce(output);
      exec.init = vi.fn().mockResolvedValue(ok("should not run"));
      exec.list = vi.fn().mockResolvedValue(listWith("previous"));

      expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
      expect(mgr.getWorkspacePath()).toBe("/ws-a");
      expect(mgr.getStore().count).toBe(1);

      const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
      try {
        expect(await mgr.ensureWorkspace("ws-missing")).toBe(false);
        expect(exec.init).not.toHaveBeenCalled();
        expect(mgr.getWorkspacePath()).toBeNull();
        expect(mgr.getStore().count).toBe(0);
        expect(errorSpy).toHaveBeenCalledWith(expect.stringContaining(expected));
      } finally {
        errorSpy.mockRestore();
      }
    },
  );

  it.each(["ws-default", "project"])(
    "initialize rejects bare workspace ID %s without calling init",
    async (selector) => {
      const mgr = new BtrfsManager(cfg);
      const exec = (mgr as any).executor;
      exec.status = vi.fn().mockResolvedValue(ok());
      exec.init = vi.fn().mockResolvedValue(ok());
      exec.list = vi.fn().mockResolvedValue(listWith("previous"));

      expect(await mgr.ensureWorkspace("/ws-a")).toBe(true);
      const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
      try {
        expect(await mgr.initialize(selector)).toBe(false);
        expect(exec.init).not.toHaveBeenCalled();
        expect(mgr.getWorkspacePath()).toBeNull();
        expect(mgr.getStore().count).toBe(0);
        expect(errorSpy).toHaveBeenCalledWith(expect.stringContaining(selector));
      } finally {
        errorSpy.mockRestore();
      }
    },
  );

  it.each([".", "..", "./rel-ws", "/abs/ws", "dir\\ws"])(
    "ensureWorkspace still falls back to init for path selector %s when status fails",
    async (selector) => {
      const mgr = new BtrfsManager(cfg);
      const exec = (mgr as any).executor;
      exec.status = vi.fn().mockResolvedValue(fail("not initialized"));
      exec.init = vi.fn().mockResolvedValue(ok());
      exec.list = vi.fn().mockResolvedValue(ok("[]"));

      expect(await mgr.ensureWorkspace(selector)).toBe(true);
      expect(exec.init).toHaveBeenCalledWith(selector);
      expect(mgr.getWorkspacePath()).toBe(selector);
    },
  );

  it("revokes an existing bare-ID binding and cache on same-ID status failure and re-binds on retry", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    exec.status = vi.fn()
      .mockResolvedValueOnce(ok("registered"))
      .mockResolvedValueOnce(fail("transient status failure"))
      .mockResolvedValueOnce(ok("recovered"));
    exec.init = vi.fn().mockResolvedValue(ok("should not run"));
    exec.list = vi.fn()
      .mockResolvedValueOnce(listWith("before-failure"))
      .mockResolvedValueOnce(listWith("after-recovery"));
    exec.checkpoint = vi.fn().mockResolvedValue(ok("done"));
    exec.rollback = vi.fn().mockResolvedValue(ok("rolled back"));

    expect(await mgr.ensureWorkspace("ws-default")).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("ws-default");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["before-failure"]);

    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      expect(await mgr.ensureWorkspace("ws-default")).toBe(false);
      expect(exec.init).not.toHaveBeenCalled();
      expect(mgr.getWorkspacePath()).toBeNull();
      expect(mgr.getStore().count).toBe(0);
      expect((await mgr.createCheckpoint({ id: "s1" })).success).toBe(false);
      expect((await mgr.rollback("before-failure")).success).toBe(false);
      expect(exec.checkpoint).not.toHaveBeenCalled();
      expect(exec.rollback).not.toHaveBeenCalled();
      expect(errorSpy).toHaveBeenCalledWith(expect.stringContaining("transient status failure"));
    } finally {
      errorSpy.mockRestore();
    }

    expect(await mgr.ensureWorkspace("ws-default")).toBe(true);
    expect(exec.init).not.toHaveBeenCalled();
    expect(mgr.getWorkspacePath()).toBe("ws-default");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["after-recovery"]);
  });

  it("prevents stale same-generation async operations from reactivating a revoked bare-ID binding", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishStaleList!: (output: CommandOutput) => void;
    const staleList = new Promise<CommandOutput>((resolve) => { finishStaleList = resolve; });
    let finishStaleStatus!: (output: CommandOutput) => void;
    const staleStatus = new Promise<CommandOutput>((resolve) => { finishStaleStatus = resolve; });
    let finishCheckpoint!: (output: CommandOutput) => void;
    const inFlightCheckpoint = new Promise<CommandOutput>((resolve) => { finishCheckpoint = resolve; });

    exec.status = vi.fn()
      .mockResolvedValueOnce(ok("initial"))
      .mockResolvedValueOnce(ok("stale-activating"))
      .mockReturnValueOnce(staleStatus)
      .mockResolvedValueOnce(fail("status failed"));
    exec.init = vi.fn().mockResolvedValue(ok());
    exec.list = vi.fn()
      .mockResolvedValueOnce(listWith("initial"))
      .mockReturnValueOnce(staleList);
    exec.checkpoint = vi.fn().mockReturnValue(inFlightCheckpoint);

    expect(await mgr.ensureWorkspace("ws-default")).toBe(true);
    expect(mgr.getStore().count).toBe(1);

    // Older same-generation setup enters activateWorkspace and waits on list,
    // another waits on status, and a checkpoint is in-flight.
    const olderActivating = mgr.ensureWorkspace("ws-default");
    await Promise.resolve();
    const olderPendingStatus = mgr.ensureWorkspace("ws-default");
    const cp = mgr.createCheckpoint({ id: "inflight" });

    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      expect(await mgr.ensureWorkspace("ws-default")).toBe(false);
    } finally {
      errorSpy.mockRestore();
    }
    expect(mgr.getWorkspacePath()).toBeNull();
    expect(mgr.getStore().count).toBe(0);

    // Completing the older same-generation operations must not reactivate or repopulate cache.
    finishStaleList(listWith("stale-cache"));
    finishStaleStatus(ok("stale-ok"));
    finishCheckpoint(created("inflight"));

    expect(await olderActivating).toBe(false);
    expect(await olderPendingStatus).toBe(false);
    expect((await cp).success).toBe(true);
    expect(mgr.getWorkspacePath()).toBeNull();
    expect(mgr.getStore().count).toBe(0);
    expect(exec.init).not.toHaveBeenCalled();
  });

  it("does not let an older failed same-ID setup revoke a newer successful setup", async () => {
    const mgr = new BtrfsManager(cfg);
    const exec = (mgr as any).executor;
    let finishOlderStatus!: (output: CommandOutput) => void;
    const olderStatus = new Promise<CommandOutput>((resolve) => { finishOlderStatus = resolve; });

    exec.status = vi.fn()
      .mockResolvedValueOnce(ok("initial"))
      .mockReturnValueOnce(olderStatus)
      .mockResolvedValueOnce(ok("newer-ok"));
    exec.list = vi.fn()
      .mockResolvedValueOnce(listWith("initial"))
      .mockResolvedValueOnce(listWith("fresh"));

    expect(await mgr.ensureWorkspace("ws-default")).toBe(true);

    const older = mgr.ensureWorkspace("ws-default");
    expect(await mgr.ensureWorkspace("ws-default")).toBe(true);
    expect(mgr.getWorkspacePath()).toBe("ws-default");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["fresh"]);

    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      finishOlderStatus(fail("stale failure"));
      expect(await older).toBe(false);
    } finally {
      errorSpy.mockRestore();
    }
    expect(mgr.getWorkspacePath()).toBe("ws-default");
    expect(mgr.getStore().getAll().map((item) => item.snapshot)).toEqual(["fresh"]);
  });

  it("revokes existing binding and cache when same-selector initialize, init fallback, or status throws", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      // 1. initialize() on an already-bound bare ID revokes binding and cache
      const mgr1 = new BtrfsManager(cfg);
      const exec1 = (mgr1 as any).executor;
      exec1.status = vi.fn().mockResolvedValue(ok());
      exec1.init = vi.fn().mockResolvedValue(ok());
      exec1.list = vi.fn().mockResolvedValue(listWith("s1"));
      expect(await mgr1.ensureWorkspace("ws-default")).toBe(true);
      expect(await mgr1.initialize("ws-default")).toBe(false);
      expect(exec1.init).not.toHaveBeenCalled();
      expect(mgr1.getWorkspacePath()).toBeNull();
      expect(mgr1.getStore().count).toBe(0);

      // 2. same-path ensureWorkspace whose status and init fail revokes binding and cache
      const mgr2 = new BtrfsManager(cfg);
      const exec2 = (mgr2 as any).executor;
      exec2.status = vi.fn().mockResolvedValueOnce(ok()).mockResolvedValueOnce(fail("status failed"));
      exec2.init = vi.fn().mockResolvedValue(fail("init failed"));
      exec2.list = vi.fn().mockResolvedValue(listWith("s2"));
      expect(await mgr2.ensureWorkspace("/ws")).toBe(true);
      expect(await mgr2.ensureWorkspace("/ws")).toBe(false);
      expect(mgr2.getWorkspacePath()).toBeNull();
      expect(mgr2.getStore().count).toBe(0);

      // 3. status rejection during same-ID re-setup revokes binding and cache
      const mgr3 = new BtrfsManager(cfg);
      const exec3 = (mgr3 as any).executor;
      exec3.status = vi.fn().mockResolvedValueOnce(ok()).mockRejectedValueOnce(new Error("boom"));
      exec3.list = vi.fn().mockResolvedValue(listWith("s3"));
      expect(await mgr3.ensureWorkspace("ws-default")).toBe(true);
      await expect(mgr3.ensureWorkspace("ws-default")).rejects.toThrow("boom");
      expect(mgr3.getWorkspacePath()).toBeNull();
      expect(mgr3.getStore().count).toBe(0);
    } finally {
      errorSpy.mockRestore();
    }
  });
});
