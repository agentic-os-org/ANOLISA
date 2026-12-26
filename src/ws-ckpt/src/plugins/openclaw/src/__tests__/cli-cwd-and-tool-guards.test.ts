import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

vi.mock("child_process", () => {
  const sym = Symbol.for("nodejs.util.promisify.custom");
  const promisifiedFn = vi.fn();
  const fn = vi.fn();
  (fn as any)[sym] = promisifiedFn;
  return { execFile: fn };
});

vi.mock("../persist.js", () => ({
  loadPersistedConfig: vi.fn(),
  persistConfig: vi.fn(() => ""),
}));

import { execFile } from "child_process";
import { CommandExecutor } from "../commands.js";
import {
  beginWorkspaceSetup,
  cwdInsideWorkspace,
  pluginState,
} from "../state.js";
import { registerTools } from "../tool-registry.js";
import type { AnyAgentTool, OpenClawPluginApi } from "../../types-shim.js";
import type { BtrfsManager } from "../btrfs-manager.js";

const execMock = (execFile as any)[
  Symbol.for("nodejs.util.promisify.custom")
] as ReturnType<typeof vi.fn>;

type ToolFactory = (ctx: Record<string, unknown>) => AnyAgentTool;

function buildTools(): Map<string, AnyAgentTool> {
  const registered = new Map<string, AnyAgentTool>();
  const api = {
    registerTool: (tool: AnyAgentTool | ToolFactory, opts?: { name?: string }) => {
      const resolved = typeof tool === "function" ? tool({ sessionKey: "test-session" }) : tool;
      registered.set(opts?.name ?? resolved.name, resolved);
    },
  } as unknown as OpenClawPluginApi;
  registerTools(api);
  return registered;
}

// ---------------------------------------------------------------------------
// 1. commands.ts — leading-dash option value binding
// ---------------------------------------------------------------------------

describe("CommandExecutor — leading-dash option value binding", () => {
  const origConfig = pluginState.resolvedConfig;

  beforeEach(() => {
    vi.clearAllMocks();
    CommandExecutor.resetCheckpointVersionForTests("ws-ckpt 0.8.0");
    execMock.mockResolvedValue({ stdout: "ok", stderr: "" });
    pluginState.resolvedConfig = origConfig;
  });

  afterEach(() => {
    pluginState.resolvedConfig = origConfig;
  });

  it("keeps two-token [flag, value] form for non-dash arguments across commands", async () => {
    const exec = new CommandExecutor();

    await exec.init("/ws");
    expect(execMock.mock.calls.at(-1)![1]).toEqual(["init", "--workspace", "/ws"]);

    await exec.checkpoint("/ws", "v1", { message: "hello", metadata: '{"k":1}' });
    expect(execMock.mock.calls.at(-1)![1]).toEqual([
      "checkpoint", "--json", "--workspace", "/ws", "--snapshot", "v1",
      "--message", "hello", "--metadata", '{"k":1}',
    ]);

    await exec.rollback("/ws", "v1");
    expect(execMock.mock.calls.at(-1)![1]).toEqual(["rollback", "--workspace", "/ws", "--snapshot", "v1"]);

    await exec.rollback("/ws", undefined, 2, true);
    expect(execMock.mock.calls.at(-1)![1]).toEqual([
      "rollback", "--workspace", "/ws", "--num-ancestors", "2", "--preview",
    ]);

    await exec.delete("v1", { workspace: "/ws", force: true });
    expect(execMock.mock.calls.at(-1)![1]).toEqual([
      "delete", "--workspace", "/ws", "--snapshot", "v1", "--force",
    ]);

    await exec.list("/ws", "json");
    expect(execMock.mock.calls.at(-1)![1]).toEqual(["list", "--workspace", "/ws", "--format", "json"]);

    await exec.diff("/ws", "a", "b");
    expect(execMock.mock.calls.at(-1)![1]).toEqual(["diff", "--workspace", "/ws", "--from", "a", "--to", "b"]);

    await exec.status("/ws", "json");
    expect(execMock.mock.calls.at(-1)![1]).toEqual(["status", "--workspace", "/ws", "--format", "json"]);

    await exec.cleanup("/ws", 5);
    expect(execMock.mock.calls.at(-1)![1]).toEqual(["cleanup", "--workspace", "/ws", "--keep", "5"]);

    await exec.config("/ws", { enableAutoCleanup: true, autoCleanupKeep: "10" });
    expect(execMock.mock.calls.at(-1)![1]).toEqual([
      "config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", "10",
    ]);
  });

  it.each(["-dir", "--help", "-h", "--version", "-V"])(
    "binds dash-prefixed workspace %j with '=' on init, list, status, cleanup, and config",
    async (ws) => {
      const exec = new CommandExecutor();

      await exec.init(ws);
      expect(execMock.mock.calls.at(-1)![1]).toEqual(["init", `--workspace=${ws}`]);

      await exec.list(ws, "json");
      expect(execMock.mock.calls.at(-1)![1]).toEqual(["list", `--workspace=${ws}`, "--format", "json"]);

      await exec.status(ws, "json");
      expect(execMock.mock.calls.at(-1)![1]).toEqual(["status", `--workspace=${ws}`, "--format", "json"]);

      await exec.cleanup(ws, -1);
      expect(execMock.mock.calls.at(-1)![1]).toEqual(["cleanup", `--workspace=${ws}`, "--keep=-1"]);

      await exec.config(ws, { enableAutoCleanup: true, autoCleanupKeep: "-1" });
      expect(execMock.mock.calls.at(-1)![1]).toEqual([
        "config", `-w=${ws}`, "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep=-1",
      ]);
    },
  );

  it.each(["--help", "-h", "--version", "-V", "-v1"])(
    "binds dash-prefixed snapshot/message/metadata %j with '=' on checkpoint, rollback, delete, and diff",
    async (token) => {
      const exec = new CommandExecutor();

      await exec.checkpoint("-ws", token, { message: token, metadata: token });
      expect(execMock.mock.calls.at(-1)![1]).toEqual([
        "checkpoint", "--json", "--workspace=-ws", `--snapshot=${token}`, `--message=${token}`, `--metadata=${token}`,
      ]);

      await exec.rollback("-ws", token);
      expect(execMock.mock.calls.at(-1)![1]).toEqual(["rollback", "--workspace=-ws", `--snapshot=${token}`]);

      await exec.delete(token, { workspace: "-ws", force: true });
      expect(execMock.mock.calls.at(-1)![1]).toEqual([
        "delete", "--workspace=-ws", `--snapshot=${token}`, "--force",
      ]);

      await exec.diff("-ws", token, token);
      expect(execMock.mock.calls.at(-1)![1]).toEqual([
        "diff", "--workspace=-ws", `--from=${token}`, `--to=${token}`,
      ]);
    },
  );

  it("binds negative numAncestors with '=' on rollback", async () => {
    const exec = new CommandExecutor();
    await exec.rollback("/ws", undefined, -1);
    expect(execMock.mock.calls.at(-1)![1]).toEqual([
      "rollback", "--workspace", "/ws", "--num-ancestors=-1",
    ]);
  });

  it("passes --help and --version bound to --workspace in resolveWorkspacePath", async () => {
    const exec = new CommandExecutor();
    execMock.mockRejectedValue(Object.assign(new Error("not found"), { code: 1, stdout: "", stderr: "workspace not found" }));

    for (const selector of ["--help", "-h", "--version", "-V"]) {
      await expect(exec.resolveWorkspacePath(selector)).rejects.toThrow(/Cannot resolve workspace/);
      expect(execMock.mock.calls.at(-1)![1]).toEqual([
        "status", `--workspace=${selector}`, "--format", "json",
      ]);
    }
  });
});

// ---------------------------------------------------------------------------
// 2. state.ts — cwdInsideWorkspace symlink/.. & beginWorkspaceSetup lock
// ---------------------------------------------------------------------------

describe("state — cwdInsideWorkspace symlink/.. and ancestor resolution", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("resolves nested symlink targets via realpathSync.native without lexical collapse", () => {
    // /tmp/aliases/link -> /tmp/sub, /tmp/aliases/jump -> link/../sub
    // Native realpath of /tmp/aliases/jump/../after is /tmp/after.
    const nativeCalls: string[] = [];
    vi.spyOn(fs.realpathSync, "native").mockImplementation(((p: fs.PathLike) => {
      const s = String(p).replace(/\\/g, "/");
      nativeCalls.push(s);
      if (s === "/tmp/aliases/jump/../after") return "/tmp/after";
      if (s === "/tmp/after") return "/tmp/after";
      if (s === "/tmp/aliases/after") return "/tmp/aliases/after";
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    }) as typeof fs.realpathSync.native);

    vi.spyOn(process, "cwd").mockReturnValue("/tmp/after");
    const insideResult = cwdInsideWorkspace("/tmp/aliases/jump/../after");
    expect(insideResult.inside).toBe(true);
    expect(nativeCalls).toContain("/tmp/aliases/jump/../after");

    vi.spyOn(process, "cwd").mockReturnValue("/tmp/aliases/after");
    const outsideResult = cwdInsideWorkspace("/tmp/aliases/jump/../after");
    expect(outsideResult.inside).toBe(false);
  });

  it("walks up raw prefixes with realpathSync.native when leaf under symlink/.. is missing", () => {
    // /tmp/link -> /var/real/sub; /var/real/new-ws does not exist yet
    vi.spyOn(fs.realpathSync, "native").mockImplementation(((p: fs.PathLike) => {
      const s = String(p).replace(/\\/g, "/");
      if (s === "/tmp/link/..") return "/var/real";
      if (s === "/tmp/link") return "/var/real/sub";
      if (s === "/var/real") return "/var/real";
      if (s === "/var/real/new-ws/child") return "/var/real/new-ws/child";
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    }) as typeof fs.realpathSync.native);

    vi.spyOn(process, "cwd").mockReturnValue("/var/real/new-ws/child");
    const res = cwdInsideWorkspace("/tmp/link/../new-ws");
    expect(res.inside).toBe(true);
  });

  it("does not lexically collapse '..' across a broken symlink ancestor", () => {
    // /tmp/broken-link is a broken symlink; only /tmp resolves, so /tmp/broken-link/../ws must NOT collapse to /tmp/ws
    vi.spyOn(fs.realpathSync, "native").mockImplementation(((p: fs.PathLike) => {
      const s = String(p).replace(/\\/g, "/");
      if (s === "/tmp") return "/tmp";
      if (s === "/tmp/ws") return "/tmp/ws";
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    }) as typeof fs.realpathSync.native);

    vi.spyOn(process, "cwd").mockReturnValue("/tmp/ws");
    const res = cwdInsideWorkspace("/tmp/broken-link/../ws");
    expect(res.inside).toBe(false);
  });

  it("resolves missing leaf under a symlinked ancestor for cwd", () => {
    // cwd is /tmp/link/deleted-sub where /tmp/link -> /var/real/sub
    vi.spyOn(fs, "lstatSync").mockImplementation(((p: fs.PathLike) => {
      const s = String(p).replace(/\\/g, "/");
      if (s === "/tmp/link") return { isSymbolicLink: () => true } as fs.Stats;
      if (s === "/tmp" || s === "/var" || s === "/var/real" || s === "/var/real/sub") {
        return { isSymbolicLink: () => false } as fs.Stats;
      }
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    }) as typeof fs.lstatSync);
    vi.spyOn(fs.realpathSync, "native").mockImplementation(((p: fs.PathLike) => {
      const s = String(p).replace(/\\/g, "/");
      if (s === "/tmp/link") return "/var/real/sub";
      if (s === "/var/real/sub") return "/var/real/sub";
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    }) as typeof fs.realpathSync.native);

    vi.spyOn(process, "cwd").mockReturnValue("/tmp/link/deleted-sub");
    const res = cwdInsideWorkspace("/var/real/sub");
    expect(res.inside).toBe(true);
  });

  it("anchors relative workspace paths against process.cwd() without collapsing '..' first", () => {
    const seen: string[] = [];
    vi.spyOn(fs.realpathSync, "native").mockImplementation(((p: fs.PathLike) => {
      const s = String(p).replace(/\\/g, "/");
      seen.push(s);
      if (s === "/tmp") return "/tmp";
      if (s === "/tmp/link/..") return "/var/real";
      if (s === "/tmp/link/../ws") return "/var/real/ws";
      if (s === "/var/real/ws") return "/var/real/ws";
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    }) as typeof fs.realpathSync.native);

    vi.spyOn(process, "cwd").mockReturnValue("/tmp");
    const res = cwdInsideWorkspace("link/../ws");
    expect(seen).toContain("/tmp/link/../ws");
    expect(res.inside).toBe(false);
  });

  it("handles empty workspace selector and all-failing realpathSync.native cleanly", () => {
    vi.spyOn(fs.realpathSync, "native").mockImplementation(() => {
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    });

    vi.spyOn(process, "cwd").mockReturnValue("/ws/sub");
    expect(cwdInsideWorkspace("").inside).toBe(true);
    expect(cwdInsideWorkspace("/ws").inside).toBe(true);
    expect(cwdInsideWorkspace("/other").inside).toBe(false);
  });

  it("handles real filesystem nested symlink/.. traversal (aliases/jump -> link/../sub) when OS permits symlinks", () => {
    const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "ckpt-nested-symlink-"));
    const aliasesDir = path.join(sandbox, "aliases");
    const subDir = path.join(sandbox, "sub");
    const afterDir = path.join(sandbox, "after");
    const linkPath = path.join(aliasesDir, "link");
    const jumpPath = path.join(aliasesDir, "jump");
    fs.mkdirSync(aliasesDir, { recursive: true });
    fs.mkdirSync(subDir, { recursive: true });
    fs.mkdirSync(afterDir, { recursive: true });

    try {
      try {
        fs.symlinkSync(subDir, linkPath, process.platform === "win32" ? "junction" : "dir");
        fs.symlinkSync(`link${path.sep}..${path.sep}sub`, jumpPath, "dir");
      } catch (err: any) {
        if (err?.code === "EPERM" || err?.code === "EACCES") {
          return;
        }
        throw err;
      }

      const nestedWs = `${jumpPath}${path.sep}..${path.sep}after`;
      const missingLeafWs = `${jumpPath}${path.sep}..${path.sep}future-after`;

      vi.spyOn(process, "cwd").mockReturnValue(afterDir);
      expect(cwdInsideWorkspace(nestedWs).inside).toBe(true);

      vi.spyOn(process, "cwd").mockReturnValue(path.join(sandbox, "future-after", "child"));
      expect(cwdInsideWorkspace(missingLeafWs).inside).toBe(true);

      vi.spyOn(process, "cwd").mockReturnValue(aliasesDir);
      expect(cwdInsideWorkspace(nestedWs).inside).toBe(false);
    } finally {
      fs.rmSync(sandbox, { recursive: true, force: true });
    }
  });

  it.skipIf(process.platform === "win32")(
    "treats literal backslashes in POSIX directory names (report\\..\\draft) as normal segments, not '..'",
    () => {
      const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "ckpt-backslash-dir-"));
      const wsDir = path.join(sandbox, "ws");
      const literalChild = path.join(wsDir, "report\\..\\draft");
      fs.mkdirSync(literalChild, { recursive: true });

      try {
        vi.spyOn(process, "cwd").mockReturnValue(literalChild);
        expect(cwdInsideWorkspace(wsDir).inside).toBe(true);
      } finally {
        fs.rmSync(sandbox, { recursive: true, force: true });
      }
    },
  );
});

describe("state — beginWorkspaceSetup idempotency and ownership", () => {
  const origSetup = pluginState.workspaceSetup;

  afterEach(() => {
    pluginState.workspaceSetup = origSetup;
  });

  it("clears workspaceSetup on first finish and ignores duplicate finish calls", async () => {
    const finishFirst = beginWorkspaceSetup("config");
    const firstSetup = pluginState.workspaceSetup;
    expect(firstSetup?.source).toBe("config");

    finishFirst();
    expect(pluginState.workspaceSetup).toBeNull();
    await expect(firstSetup!.done).resolves.toBeUndefined();

    // Start a newer setup, then call the stale finish closure again.
    const finishSecond = beginWorkspaceSetup("session");
    const secondSetup = pluginState.workspaceSetup;
    expect(secondSetup?.source).toBe("session");

    finishFirst();
    expect(pluginState.workspaceSetup).toBe(secondSetup);

    finishSecond();
    expect(pluginState.workspaceSetup).toBeNull();
    await expect(secondSetup!.done).resolves.toBeUndefined();
  });

  it("does not clear a newer concurrent setup when an older setup finishes later", async () => {
    const finishOlder = beginWorkspaceSetup("session");
    const olderSetup = pluginState.workspaceSetup!;

    const finishNewer = beginWorkspaceSetup("config");
    const newerSetup = pluginState.workspaceSetup!;

    finishOlder();
    await expect(olderSetup.done).resolves.toBeUndefined();
    expect(pluginState.workspaceSetup).toBe(newerSetup);

    finishNewer();
    await expect(newerSetup.done).resolves.toBeUndefined();
    expect(pluginState.workspaceSetup).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// 3. tool-registry.ts — Runtime parameter validation at LLM boundary
// ---------------------------------------------------------------------------

describe("tool-registry — runtime parameter validation guards", () => {
  let tools: Map<string, AnyAgentTool>;
  let mockManager: any;
  const origManager = pluginState.manager;
  const origReady = pluginState.environmentReady;
  const origConfig = pluginState.resolvedConfig;
  const origSetup = pluginState.workspaceSetup;

  beforeEach(() => {
    vi.clearAllMocks();
    execMock.mockResolvedValue({ stdout: "ok", stderr: "" });
    mockManager = {
      createCheckpoint: vi.fn().mockResolvedValue({ success: true, message: "Checkpoint created: s1", snapshot: "s1" }),
      rollback: vi.fn().mockResolvedValue({ success: true, target: "s1", message: "Rolled back" }),
      getWorkspacePath: vi.fn().mockReturnValue("/ws"),
      getWorkspaceGeneration: vi.fn().mockReturnValue(0),
      listCheckpoints: vi.fn().mockResolvedValue([]),
      execDiffRaw: vi.fn().mockResolvedValue({ success: true, text: "diff" }),
      getStatus: vi.fn().mockResolvedValue({ success: true, daemonRunning: true, message: "status ok" }),
      getStore: vi.fn().mockReturnValue({ remove: vi.fn() }),
    };
    pluginState.manager = mockManager as unknown as BtrfsManager;
    pluginState.environmentReady = true;
    pluginState.resolvedConfig = { workspace: "/ws", autoCheckpoint: false };
    pluginState.workspaceSetup = null;
    vi.spyOn(process, "cwd").mockReturnValue("/outside");
    tools = buildTools();
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
    pluginState.workspaceSetup = origSetup;
    vi.restoreAllMocks();
  });

  it.each([null, [], "str", 42, true])(
    "returns structured error without throwing when params is non-object (%j) across all 7 tools",
    async (badParams) => {
      for (const tool of tools.values()) {
        const res = await tool.execute("call-1", badParams as any);
        expect(res.details).toEqual({ status: "failed" });
        expect(res.content[0].text).toMatch(/expected an object/i);
      }
      expect(execMock).not.toHaveBeenCalled();
    },
  );

  it("ws-ckpt-config accepts view with omitted value and primitive boolean/number values safely", async () => {
    const configTool = tools.get("ws-ckpt-config")!;

    execMock.mockResolvedValueOnce({
      stdout: JSON.stringify({ schema: "ws-ckpt-policy/v1", effective: { is_disabled: true } }),
      stderr: "",
    });
    const viewRes = await configTool.execute("c0", { action: "view" });
    expect(viewRes.details).toBeUndefined();
    expect(viewRes.content[0].text).toContain("autoCheckpoint");

    const boolRes = await configTool.execute("c1", {
      action: "update",
      key: "autoCheckpoint",
      value: true,
    });
    expect(boolRes.details).toBeUndefined();
    expect(pluginState.resolvedConfig?.autoCheckpoint).toBe(true);

    const numRes = await configTool.execute("c2", {
      action: "update",
      key: "maxSnapshotsNum",
      value: 15,
    });
    expect(numRes.details).toBeUndefined();
    expect(numRes.content[0].text).toContain("15");
    expect(execMock).toHaveBeenCalledWith(
      "ws-ckpt",
      ["config", "-w", "/ws", "--format", "json", "--enable-auto-cleanup", "--auto-cleanup-keep", "15"],
      expect.any(Object),
    );
  });

  it("ws-ckpt-config maps daemon query failures and keeps the empty-stderr fallback", async () => {
    const configTool = tools.get("ws-ckpt-config")!;

    execMock.mockRejectedValueOnce({
      code: 1,
      stderr: "\x1b[31mError [WorkspaceNotFound]: workspace not found: /tmp/snapshot-timeout\x1b[0m",
    });
    const mapped = await configTool.execute("c-view-err", { action: "view" });
    expect(mapped.content[0].text).toContain("Workspace not found.");
    expect(mapped.content[0].text).not.toContain("\x1b");
    expect(mapped.content[0].text).not.toContain("snapshot-timeout");

    const configSpy = vi
      .spyOn(CommandExecutor.prototype, "config")
      .mockResolvedValueOnce({ exitCode: 1, stdout: "", stderr: "   " });
    const empty = await configTool.execute("c-view-empty", { action: "view" });
    configSpy.mockRestore();
    expect(empty.content[0].text).toContain("no output");
  });

  it.each([
    { label: "maxSnapshotsNum unset", key: "maxSnapshotsNum", value: "unset", prefix: "Failed to reset workspace policy:" },
    { label: "maxSnapshotsNum set", key: "maxSnapshotsNum", value: "5", prefix: "Failed to configure workspace:" },
    { label: "maxSnapshotsDuration unset", key: "maxSnapshotsDuration", value: "unset", prefix: "Failed to reset workspace policy:" },
    { label: "maxSnapshotsDuration set", key: "maxSnapshotsDuration", value: "7d", prefix: "Failed to configure workspace:" },
  ])("ws-ckpt-config maps $label failures", async ({ key, value, prefix }) => {
    const configTool = tools.get("ws-ckpt-config")!;
    execMock.mockRejectedValueOnce({
      code: 1,
      stderr: "\x1b[31mError [WorkspaceNotFound]: workspace not found: /tmp/snapshot-timeout\x1b[0m",
    });
    const res = await configTool.execute("c-update-err", { action: "update", key, value });
    expect(res.details).toEqual({ status: "failed" });
    expect(res.content[0].text).toContain(prefix);
    expect(res.content[0].text).toContain("Workspace not found.");
    expect(res.content[0].text).not.toContain("\x1b");
    expect(res.content[0].text).not.toContain("snapshot-timeout");
  });

  it.each([
    { label: "non-string action (number)", params: { action: 123 } },
    { label: "non-string action (object)", params: { action: {} } },
    { label: "non-string action (null)", params: { action: null } },
    { label: "non-string key (number)", params: { action: "update", key: 42, value: "x" } },
    { label: "non-string key (array)", params: { action: "update", key: ["workspace"], value: "/ws" } },
    { label: "non-string key (null)", params: { action: "update", key: null, value: "x" } },
    { label: "non-primitive value (object)", params: { action: "update", key: "workspace", value: { path: "/ws" } } },
    { label: "non-primitive value (array)", params: { action: "update", key: "cronSchedules", value: ["0 * * * *"] } },
    { label: "non-primitive value (null)", params: { action: "update", key: "autoCheckpoint", value: null } },
    { label: "non-finite value (NaN)", params: { action: "update", key: "maxSnapshotsNum", value: Number.NaN } },
    { label: "non-finite value (Infinity)", params: { action: "update", key: "maxSnapshotsNum", value: Number.POSITIVE_INFINITY } },
    { label: "unknown string key", params: { action: "update", key: "nonexistentKey", value: "abc" } },
  ])("ws-ckpt-config returns structured error for $label", async ({ params }) => {
    const configTool = tools.get("ws-ckpt-config")!;
    const res = await configTool.execute("c-bad", params as any);
    expect(res.details).toEqual({ status: "failed" });
    expect(res.content[0].text).toBeTruthy();
    expect(execMock).not.toHaveBeenCalled();
  });

  it.each([
    { label: "number id", params: { id: 123 } },
    { label: "boolean id", params: { id: true } },
    { label: "null id", params: { id: null } },
    { label: "object id", params: { id: {} } },
    { label: "array id", params: { id: ["s1"] } },
    { label: "number message", params: { id: "s1", message: 99 } },
    { label: "object message", params: { id: "s1", message: { m: 1 } } },
    { label: "null message", params: { id: "s1", message: null } },
    { label: "number workspace", params: { id: "s1", workspace: 404 } },
    { label: "array workspace", params: { id: "s1", workspace: ["/ws"] } },
    { label: "null workspace", params: { id: "s1", workspace: null } },
  ])("ws-ckpt-checkpoint returns structured error for $label", async ({ params }) => {
    const tool = tools.get("ws-ckpt-checkpoint")!;
    const res = await tool.execute("cp-bad", params as any);
    expect(res.details).toEqual({ status: "failed" });
    expect(res.content[0].text).toMatch(/expected a string/i);
    expect(mockManager.createCheckpoint).not.toHaveBeenCalled();
    expect(execMock).not.toHaveBeenCalled();
  });

  it("ws-ckpt-checkpoint ignores extra circular properties without throwing", async () => {
    const tool = tools.get("ws-ckpt-checkpoint")!;
    const circular: Record<string, unknown> = { id: "s1", message: "ok" };
    circular.self = circular;

    const res = await tool.execute("cp-circ", circular);
    expect(res.details).toBeUndefined();
    expect(mockManager.createCheckpoint).toHaveBeenCalledWith({ id: "s1", message: "ok" });
  });

  it.each([
    { label: "number target", params: { target: 123 } },
    { label: "object target", params: { target: { id: "s1" } } },
    { label: "array target", params: { target: ["s1"] } },
    { label: "null target", params: { target: null } },
    { label: "number workspace", params: { target: "s1", workspace: 123 } },
    { label: "boolean workspace", params: { target: "s1", workspace: true } },
    { label: "null workspace", params: { target: "s1", workspace: null } },
    { label: "string numAncestors", params: { numAncestors: "2" } },
    { label: "float numAncestors", params: { numAncestors: 1.5 } },
    { label: "zero numAncestors", params: { numAncestors: 0 } },
    { label: "negative numAncestors", params: { numAncestors: -1 } },
    { label: "null numAncestors", params: { numAncestors: null } },
    { label: "object numAncestors", params: { numAncestors: {} } },
    { label: "string preview", params: { target: "s1", preview: "true" } },
    { label: "number preview", params: { target: "s1", preview: 1 } },
    { label: "null preview", params: { target: "s1", preview: null } },
  ])("ws-ckpt-rollback returns structured error for $label", async ({ params }) => {
    const tool = tools.get("ws-ckpt-rollback")!;
    const res = await tool.execute("rb-bad", params as any);
    expect(res.details).toEqual({ status: "failed" });
    expect(mockManager.rollback).not.toHaveBeenCalled();
    expect(execMock).not.toHaveBeenCalled();
  });

  it("ws-ckpt-rollback accepts valid numAncestors with explicit or omitted preview", async () => {
    const tool = tools.get("ws-ckpt-rollback")!;
    const res = await tool.execute("rb-ok", { numAncestors: 2, preview: true });
    expect(res.details).toBeUndefined();
    expect(mockManager.rollback).toHaveBeenCalledWith(undefined, 2, true);

    const defaultPreviewRes = await tool.execute("rb-ok-2", { target: "s1" });
    expect(defaultPreviewRes.details).toBeUndefined();
    expect(mockManager.rollback).toHaveBeenCalledWith("s1", undefined, false);
  });

  it.each([
    { label: "number from", params: { from: 1 } },
    { label: "boolean from", params: { from: false } },
    { label: "null from", params: { from: null } },
    { label: "object from", params: { from: {} } },
    { label: "array from", params: { from: ["a"] } },
    { label: "number to", params: { from: "a", to: 2 } },
    { label: "null to", params: { from: "a", to: null } },
    { label: "array to", params: { from: "a", to: ["b"] } },
  ])("ws-ckpt-diff returns structured error for $label", async ({ params }) => {
    const tool = tools.get("ws-ckpt-diff")!;
    const res = await tool.execute("diff-bad", params as any);
    expect(res.details).toEqual({ status: "failed" });
    expect(res.content[0].text).toMatch(/expected a string/i);
    expect(mockManager.execDiffRaw).not.toHaveBeenCalled();
  });

  it("ws-ckpt-diff passes valid string arguments to handler", async () => {
    const tool = tools.get("ws-ckpt-diff")!;
    const res = await tool.execute("diff-ok", { from: "s1", to: "s2" });
    expect(res.details).toBeUndefined();
    expect(mockManager.execDiffRaw).toHaveBeenCalledWith("s1", "s2");
  });

  it.each([
    { label: "number snapshot", params: { snapshot: 123 } },
    { label: "boolean snapshot", params: { snapshot: true } },
    { label: "null snapshot", params: { snapshot: null } },
    { label: "object snapshot", params: { snapshot: {} } },
    { label: "array snapshot", params: { snapshot: ["s1"] } },
    { label: "number workspace", params: { snapshot: "s1", workspace: 9 } },
    { label: "null workspace", params: { snapshot: "s1", workspace: null } },
    { label: "object workspace", params: { snapshot: "s1", workspace: {} } },
  ])("ws-ckpt-delete returns structured error for $label", async ({ params }) => {
    const tool = tools.get("ws-ckpt-delete")!;
    const res = await tool.execute("del-bad", params as any);
    expect(res.details).toEqual({ status: "failed" });
    expect(res.content[0].text).toMatch(/expected a string/i);
    expect(execMock).not.toHaveBeenCalled();
  });

  it("ws-ckpt-delete passes valid string arguments to handler", async () => {
    const tool = tools.get("ws-ckpt-delete")!;
    const res = await tool.execute("del-ok", { snapshot: "s1", workspace: "/ws" });
    expect(res.details).toBeUndefined();
    expect(execMock).toHaveBeenCalledWith(
      "ws-ckpt",
      ["delete", "--workspace", "/ws", "--snapshot", "s1", "--force"],
      expect.any(Object),
    );
  });

  it("ws-ckpt-list and ws-ckpt-status work with empty or undefined params", async () => {
    const listTool = tools.get("ws-ckpt-list")!;
    const statusTool = tools.get("ws-ckpt-status")!;

    expect((await listTool.execute("l1", {})).details).toBeUndefined();
    expect((await listTool.execute("l2", undefined as any)).details).toBeUndefined();
    expect((await statusTool.execute("s1", {})).details).toBeUndefined();
    expect((await statusTool.execute("s2", undefined as any)).details).toBeUndefined();
  });

  it("ws-ckpt-config schema advertises string, number, and boolean for value and matches execute()", async () => {
    const configTool = tools.get("ws-ckpt-config")!;
    const props = (configTool.parameters as Record<string, any>).properties;
    const allowedTypes: string[] = Array.isArray(props.value.type)
      ? props.value.type
      : [props.value.type];
    expect(allowedTypes).toEqual(["string", "number", "boolean"]);

    const matchesSchema = (candidate: unknown): boolean =>
      allowedTypes.includes(typeof candidate);

    expect(matchesSchema("7d")).toBe(true);
    expect(matchesSchema(15)).toBe(true);
    expect(matchesSchema(false)).toBe(true);
    expect(matchesSchema(null)).toBe(false);
    expect(matchesSchema({})).toBe(false);
    expect(matchesSchema(["7d"])).toBe(false);

    execMock.mockResolvedValue({ stdout: "updated", stderr: "" });
    const numRes = await configTool.execute("cfg-schema-num", {
      action: "update",
      key: "maxSnapshotsNum",
      value: 15,
    });
    expect(numRes.details).toBeUndefined();
  });

  it.skipIf(process.platform === "win32")(
    "checkpoint and rollback refuse literal-backslash POSIX cwd (report\\..\\draft) before invoking CLI",
    async () => {
      const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "ckpt-backslash-tool-"));
      const wsDir = path.join(sandbox, "ws");
      const literalChild = path.join(wsDir, "report\\..\\draft");
      fs.mkdirSync(literalChild, { recursive: true });

      try {
        pluginState.resolvedConfig = { workspace: wsDir, autoCheckpoint: false };
        mockManager.getWorkspacePath.mockReturnValue(wsDir);
        vi.spyOn(process, "cwd").mockReturnValue(literalChild);

        const ckptRes = await tools.get("ws-ckpt-checkpoint")!.execute("c-bs", {
          id: "snap-1",
          workspace: wsDir,
        });
        expect(ckptRes.details).toEqual({ status: "failed" });
        expect(ckptRes.content[0].text).toMatch(/inside workspace/i);

        const rbRes = await tools.get("ws-ckpt-rollback")!.execute("r-bs", {
          target: "snap-1",
          workspace: wsDir,
        });
        expect(rbRes.details).toEqual({ status: "failed" });
        expect(rbRes.content[0].text).toMatch(/inside workspace/i);

        expect(mockManager.createCheckpoint).not.toHaveBeenCalled();
        expect(mockManager.rollback).not.toHaveBeenCalled();
        expect(execMock).not.toHaveBeenCalled();
      } finally {
        fs.rmSync(sandbox, { recursive: true, force: true });
      }
    },
  );

  it("checkpoint and rollback refuse nested-symlink workspace alias (aliases/jump/../after) before invoking CLI", async () => {
    const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "ckpt-nested-tool-"));
    const aliasesDir = path.join(sandbox, "aliases");
    const subDir = path.join(sandbox, "sub");
    const afterDir = path.join(sandbox, "after");
    const linkPath = path.join(aliasesDir, "link");
    const jumpPath = path.join(aliasesDir, "jump");
    fs.mkdirSync(aliasesDir, { recursive: true });
    fs.mkdirSync(subDir, { recursive: true });
    fs.mkdirSync(afterDir, { recursive: true });

    try {
      try {
        fs.symlinkSync(subDir, linkPath, process.platform === "win32" ? "junction" : "dir");
        fs.symlinkSync(`link${path.sep}..${path.sep}sub`, jumpPath, "dir");
      } catch (err: any) {
        if (err?.code === "EPERM" || err?.code === "EACCES") {
          return;
        }
        throw err;
      }

      const nestedWs = `${jumpPath}${path.sep}..${path.sep}after`;
      pluginState.resolvedConfig = { workspace: nestedWs, autoCheckpoint: false };
      mockManager.getWorkspacePath.mockReturnValue(nestedWs);
      vi.spyOn(process, "cwd").mockReturnValue(afterDir);

      const ckptRes = await tools.get("ws-ckpt-checkpoint")!.execute("c-nested", {
        id: "snap-1",
        workspace: nestedWs,
      });
      expect(ckptRes.details).toEqual({ status: "failed" });
      expect(ckptRes.content[0].text).toMatch(/inside workspace/i);

      const rbRes = await tools.get("ws-ckpt-rollback")!.execute("r-nested", {
        target: "snap-1",
        workspace: nestedWs,
      });
      expect(rbRes.details).toEqual({ status: "failed" });
      expect(rbRes.content[0].text).toMatch(/inside workspace/i);

      expect(mockManager.createCheckpoint).not.toHaveBeenCalled();
      expect(mockManager.rollback).not.toHaveBeenCalled();
      expect(execMock).not.toHaveBeenCalled();
    } finally {
      fs.rmSync(sandbox, { recursive: true, force: true });
    }
  });
});
