import { describe, it, expect, vi, beforeEach } from "vitest";
import { join } from "path";

// We need to mock the promisified execFile that commands.ts uses internally.
// The module does: const execFileAsync = promisify(execFile);
// We mock the entire child_process so execFile's callback-based API works
// with promisify.
// execFile has a custom promisify symbol, so we mock it on that symbol too.
vi.mock("child_process", () => {
  const sym = Symbol.for("nodejs.util.promisify.custom");
  const promisifiedFn = vi.fn();
  const fn = vi.fn();
  (fn as any)[sym] = promisifiedFn;
  return { execFile: fn };
});

vi.mock("fs", async (importOriginal) => {
  const fs = await importOriginal<typeof import("fs")>();
  return {
    ...fs,
    mkdtempSync: vi.fn(fs.mkdtempSync),
    writeFileSync: vi.fn(fs.writeFileSync),
    unlinkSync: vi.fn(fs.unlinkSync),
    rmdirSync: vi.fn(fs.rmdirSync),
  };
});

import { execFile } from "child_process";
import { mkdtempSync, rmdirSync, unlinkSync, writeFileSync } from "fs";
import { CommandExecutor, runCrontab } from "../commands.js";

const promisifiedMock = (execFile as any)[
  Symbol.for("nodejs.util.promisify.custom")
] as ReturnType<typeof vi.fn>;

function mockSuccess(stdout = "", stderr = "") {
  promisifiedMock.mockResolvedValue({ stdout, stderr });
}

function mockFailure(code: number, stderr = "", stdout = "") {
  const err: any = new Error("command failed");
  err.code = code;
  err.stdout = stdout;
  err.stderr = stderr;
  promisifiedMock.mockRejectedValue(err);
}

describe("CommandExecutor", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    CommandExecutor.resetCheckpointVersionForTests("ws-ckpt 0.8.0");
  });

  describe("init", () => {
    it("returns success", async () => {
      mockSuccess("initialized");
      const exec = new CommandExecutor();
      const r = await exec.init("/my/ws");
      expect(r.exitCode).toBe(0);
      expect(r.stdout).toBe("initialized");
    });
  });

  describe("checkpoint", () => {
    it.each(["ws-ckpt 0.7.9", "invalid"])("blocks %s before any write", async (version) => {
      CommandExecutor.resetCheckpointVersionForTests();
      mockSuccess(version);
      const r = await new CommandExecutor().checkpoint("/ws", "snap");
      expect(r.exitCode).not.toBe(0);
      expect(r.stderr).toContain("0.8.0");
      expect(promisifiedMock.mock.calls.map((call) => call[1])).toEqual([["--version"]]);
    });

    it("shares one version probe across concurrent executors", async () => {
      CommandExecutor.resetCheckpointVersionForTests();
      mockSuccess("ws-ckpt 0.8.0\n");
      await Promise.all(["first", "second"].map((id) => new CommandExecutor().checkpoint("/ws", id)));
      const calls = promisifiedMock.mock.calls.map((call) => call[1]);
      expect(calls.map((args) => args[0])).toEqual(["--version", "checkpoint", "checkpoint"]);
      expect(calls[1]).toContain("--json");
      expect(calls[2]).toContain("--json");
    });

    it("basic call", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.checkpoint("/ws", "snap1", { message: "test" });
      expect(r.exitCode).toBe(0);
    });

    it.each(["- first item\n- second item", "--help"])(
      "keeps a dash-prefixed message attached to its option: %j",
      async (message) => {
        mockSuccess("ok");
        const metadata = '{"turn":1}';
        await new CommandExecutor().checkpoint("/ws", "snap1", { message, metadata });
        const args = promisifiedMock.mock.calls[0][1];
        expect(args.slice(-3)).toEqual([`--message=${message}`, "--metadata", metadata]);
      },
    );

    it("with metadata", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      await exec.checkpoint("/ws", "snap1", {
        message: "m",
        metadata: '{"k":"v"}',
      });
      expect(promisifiedMock).toHaveBeenCalled();
    });

    it("no options", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.checkpoint("/ws", "snap1");
      expect(r.exitCode).toBe(0);
    });
  });

  describe("rollback", () => {
    it("uses the cleanup-compatible timeout and returns success", async () => {
      mockSuccess("rolled back");
      const exec = new CommandExecutor();
      const r = await exec.rollback("/ws", "snap1");
      expect(r.exitCode).toBe(0);
      expect(promisifiedMock.mock.calls[0][2].timeout).toBe(240_000);
    });

    it("passes preview flag", async () => {
      mockSuccess("preview");
      const exec = new CommandExecutor();
      await exec.rollback("/ws", "snap1", undefined, true);
      const args = promisifiedMock.mock.calls[0][1];
      expect(args).toContain("--preview");
    });
  });

  describe("delete", () => {
    it("with force and workspace", async () => {
      mockSuccess("deleted");
      const exec = new CommandExecutor();
      const r = await exec.delete("snap1", { workspace: "/ws", force: true });
      expect(r.exitCode).toBe(0);
    });

    it("no options", async () => {
      mockSuccess("deleted");
      const exec = new CommandExecutor();
      const r = await exec.delete("snap1");
      expect(r.exitCode).toBe(0);
    });
  });

  describe("list", () => {
    it("json format", async () => {
      mockSuccess("[]");
      const exec = new CommandExecutor();
      const r = await exec.list("/ws", "json");
      expect(r.exitCode).toBe(0);
    });

    it("table format", async () => {
      mockSuccess("ID  MESSAGE");
      const exec = new CommandExecutor();
      const r = await exec.list("/ws", "table");
      expect(r.exitCode).toBe(0);
    });

    it("default format", async () => {
      mockSuccess("[]");
      const exec = new CommandExecutor();
      const r = await exec.list("/ws");
      expect(r.exitCode).toBe(0);
    });
  });

  describe("diff", () => {
    it("passes from and to", async () => {
      mockSuccess("diff output");
      const exec = new CommandExecutor();
      const r = await exec.diff("/ws", "a", "b");
      expect(r.exitCode).toBe(0);
      expect(r.stdout).toBe("diff output");
    });
  });

  describe("status", () => {
    it("without workspace", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.status();
      expect(r.exitCode).toBe(0);
    });

    it("with workspace", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.status("/ws");
      expect(r.exitCode).toBe(0);
    });
  });

  describe("cleanup", () => {
    it("with keep", async () => {
      mockSuccess("cleaned");
      const exec = new CommandExecutor();
      const r = await exec.cleanup("/ws", 5);
      expect(r.exitCode).toBe(0);
    });

    it("without keep", async () => {
      mockSuccess("cleaned");
      const exec = new CommandExecutor();
      const r = await exec.cleanup("/ws");
      expect(r.exitCode).toBe(0);
    });
  });

  describe("config", () => {
    it("returns error when no workspace", async () => {
      const exec = new CommandExecutor();
      const r = await exec.config(undefined);
      expect(r.exitCode).toBe(2);
      expect(r.stderr).toContain("No workspace");
    });

    it("with explicit workspace", async () => {
      mockSuccess('{"schema":"ws-ckpt-policy/v1"}');
      const exec = new CommandExecutor();
      const r = await exec.config("/ws");
      expect(r.exitCode).toBe(0);
      expect(r.usedWorkspace).toBe("/ws");
    });

    it("reset flag", async () => {
      mockSuccess("reset");
      const exec = new CommandExecutor();
      const r = await exec.config("/ws", { reset: true });
      expect(r.exitCode).toBe(0);
    });

    it("enable-auto-cleanup with keep", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.config("/ws", {
        enableAutoCleanup: true,
        autoCleanupKeep: "10",
      });
      expect(r.exitCode).toBe(0);
    });

    it("disable-auto-cleanup", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.config("/ws", { disableAutoCleanup: true });
      expect(r.exitCode).toBe(0);
    });
  });

  describe("error handling", () => {
    it("returns non-zero exit code", async () => {
      mockFailure(1, "something went wrong");
      const exec = new CommandExecutor();
      const r = await exec.init("/ws");
      expect(r.exitCode).toBe(1);
      expect(r.stderr).toContain("something went wrong");
    });

    it("exit code defaults to 1 when code is string", async () => {
      const err: any = new Error("generic");
      err.code = "ENOENT";
      err.stdout = "";
      err.stderr = "not found";
      promisifiedMock.mockRejectedValue(err);
      const exec = new CommandExecutor();
      const r = await exec.init("/ws");
      expect(r.exitCode).toBe(1);
    });

    it("falls back to spawn diagnostic when command is missing and stderr is empty", async () => {
      const err: any = new Error("spawn ws-ckpt ENOENT");
      err.code = "ENOENT";
      err.cmd = "ws-ckpt checkpoint --workspace /ws --message secret-user-prompt";
      err.stdout = "";
      err.stderr = "";
      promisifiedMock.mockRejectedValue(err);
      const exec = new CommandExecutor();
      const r = await exec.checkpoint("/ws", "snap1", { message: "secret-user-prompt" });
      expect(r.exitCode).toBe(1);
      expect(r.stderr).toBe("spawn ws-ckpt ENOENT");
      expect(r.stderr).not.toContain("secret-user-prompt");
    });

    it("reports signal termination on timeout without echoing command arguments", async () => {
      const err: any = new Error(
        "Command failed: ws-ckpt checkpoint --workspace /ws --message secret-user-prompt\n",
      );
      err.code = null;
      err.killed = true;
      err.signal = "SIGTERM";
      err.cmd = "ws-ckpt checkpoint --workspace /ws --message secret-user-prompt";
      err.stdout = "";
      err.stderr = "";
      promisifiedMock.mockRejectedValue(err);
      const exec = new CommandExecutor();
      const r = await exec.checkpoint("/ws", "snap1", { message: "secret-user-prompt" });
      expect(r.exitCode).toBe(1);
      expect(r.stderr).toContain("SIGTERM");
      expect(r.stderr).toContain("timeout");
      expect(r.stderr).not.toContain("secret-user-prompt");
    });

    it.each([
      ["empty string", ""],
      ["whitespace only", "   \n\t  "],
    ])(
      "replaces %s stderr with sanitized exit-code diagnostic",
      async (_label, blankStderr) => {
        const err: any = new Error(
          "Command failed: ws-ckpt checkpoint --workspace /ws --metadata secret-meta\n",
        );
        err.code = 2;
        err.cmd = "ws-ckpt checkpoint --workspace /ws --metadata secret-meta";
        err.stdout = "";
        err.stderr = blankStderr;
        promisifiedMock.mockRejectedValue(err);
        const exec = new CommandExecutor();
        const r = await exec.checkpoint("/ws", "snap1", { metadata: "secret-meta" });
        expect(r.exitCode).toBe(2);
        expect(r.stderr).toBe('Command "ws-ckpt" exited with code 2');
        expect(r.stderr).not.toContain("secret-meta");
      },
    );

    it("preserves non-empty stderr verbatim", async () => {
      mockFailure(1, "  workspace locked by another process\n");
      const exec = new CommandExecutor();
      const r = await exec.init("/ws");
      expect(r.exitCode).toBe(1);
      expect(r.stderr).toBe("  workspace locked by another process\n");
    });

    it("falls back to Unknown command error when stderr and message are blank", async () => {
      promisifiedMock.mockRejectedValue({ stderr: "   \n", message: "  " });
      const exec = new CommandExecutor();
      const r = await exec.init("/ws");
      expect(r.exitCode).toBe(1);
      expect(r.stderr).toBe("Unknown command error");
    });
  });

  describe("rollback — numAncestors", () => {
    it("passes numAncestors as-is when autoCheckpoint is not enabled", async () => {
      mockSuccess("rolled back");
      const exec = new CommandExecutor();
      const r = await exec.rollback("/ws", undefined, 2);
      expect(r.exitCode).toBe(0);
      const args = promisifiedMock.mock.calls[0][1];
      expect(args).toContain("--num-ancestors");
      expect(args).toContain("2");
    });

    it("throws when neither target nor numAncestors", async () => {
      const exec = new CommandExecutor();
      await expect(exec.rollback("/ws")).rejects.toThrow("Either");
    });

    it.each([false, true])(
      "rejects target together with numAncestors without running the CLI (preview=%s)",
      async (preview) => {
        mockSuccess("rolled back");
        const exec = new CommandExecutor();
        await expect(exec.rollback("/ws", "snap-1", 2, preview)).rejects.toThrow(
          "'target' and 'numAncestors' are mutually exclusive",
        );
        expect(promisifiedMock).not.toHaveBeenCalled();
      },
    );

    it("passes only --snapshot when only target is given", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      await exec.rollback("/ws", "snap-1");
      expect(promisifiedMock.mock.calls[0][1]).toEqual([
        "rollback", "--workspace", "/ws", "--snapshot", "snap-1",
      ]);
    });

    it("treats an empty target as absent when numAncestors is given", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      await exec.rollback("/ws", "", 2);
      expect(promisifiedMock.mock.calls[0][1]).toEqual([
        "rollback", "--workspace", "/ws", "--num-ancestors", "2",
      ]);
    });

    it("uses numAncestors when target is undefined", async () => {
      mockSuccess("ok");
      const exec = new CommandExecutor();
      const r = await exec.rollback("/ws", undefined, 1);
      expect(r.exitCode).toBe(0);
      const args = promisifiedMock.mock.calls[0][1];
      expect(args).toContain("--num-ancestors");
      expect(args).not.toContain("--snapshot");
    });
  });
});

// ---------------------------------------------------------------------------
// runCrontab
// ---------------------------------------------------------------------------

describe("runCrontab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("runs crontab -l successfully", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "line1\n", stderr: "" });
    const r = await runCrontab(["-l"]);
    expect(r.exitCode).toBe(0);
    expect(r.stdout).toBe("line1\n");
  });

  it("returns error on failure without input", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "permission denied";
    promisifiedMock.mockRejectedValue(err);
    const r = await runCrontab(["-l"]);
    expect(r.exitCode).toBe(1);
    expect(r.stderr).toContain("permission denied");
  });

  it("returns exitCode 1 for string error code", async () => {
    const err: any = new Error("fail");
    err.code = "ENOENT";
    err.stderr = "not found";
    promisifiedMock.mockRejectedValue(err);
    const r = await runCrontab(["-l"]);
    expect(r.exitCode).toBe(1);
  });

  it("runs with input via temp file", async () => {
    promisifiedMock.mockResolvedValue({ stdout: "", stderr: "" });
    const r = await runCrontab(["-"], { input: "line1\n" });
    expect(r.exitCode).toBe(0);
  });

  it("handles error with input", async () => {
    const err: any = new Error("fail");
    err.code = 1;
    err.stdout = "";
    err.stderr = "error";
    promisifiedMock.mockRejectedValue(err);
    const r = await runCrontab(["-"], { input: "line1\n" });
    expect(r).toEqual({ exitCode: 1, stdout: "", stderr: "error" });
  });

  it("returns structured error when temp directory creation fails", async () => {
    vi.mocked(mkdtempSync).mockImplementationOnce(() => {
      throw Object.assign(new Error("cannot create temp directory"), { code: "EACCES" });
    });
    const r = await runCrontab(["-"], { input: "line1\n" });
    expect(r).toEqual({ exitCode: 1, stdout: "", stderr: "cannot create temp directory" });
    expect(writeFileSync).not.toHaveBeenCalled();
    expect(promisifiedMock).not.toHaveBeenCalled();
    expect(unlinkSync).not.toHaveBeenCalled();
    expect(rmdirSync).not.toHaveBeenCalled();
  });

  it.each(["missing file", "partial file"])(
    "cleans up after a write failure with a %s",
    async (scenario) => {
      const dir = "crontab-test-dir";
      vi.mocked(mkdtempSync).mockReturnValueOnce(dir);
      vi.mocked(writeFileSync).mockImplementationOnce(() => {
        throw Object.assign(new Error("cannot write crontab"), { code: "ENOSPC" });
      });
      vi.mocked(unlinkSync).mockImplementationOnce(() => {
        if (scenario === "missing file") {
          throw Object.assign(new Error("no crontab file"), { code: "ENOENT" });
        }
      });
      vi.mocked(rmdirSync).mockImplementationOnce(() => {});

      const r = await runCrontab(["-"], { input: "line1\n" });
      expect(r).toEqual({ exitCode: 1, stdout: "", stderr: "cannot write crontab" });
      expect(promisifiedMock).not.toHaveBeenCalled();
      expect(unlinkSync).toHaveBeenCalledExactlyOnceWith(join(dir, "crontab"));
      expect(rmdirSync).toHaveBeenCalledExactlyOnceWith(dir);
    },
  );

  it.each([
    ["without input", ["-l"], undefined],
    ["with input", ["-"], { input: "0 * * * * echo secret\n" }],
  ] as const)(
    "reports diagnostic when crontab fails with blank stderr (%s)",
    async (_label, args, opts) => {
      const err: any = new Error("spawn crontab ENOENT");
      err.code = "ENOENT";
      err.cmd = "crontab /tmp/secret-path";
      err.stdout = "";
      err.stderr = "  \n";
      promisifiedMock.mockRejectedValue(err);

      const r = await runCrontab([...args], opts);
      expect(r.exitCode).toBe(1);
      expect(r.stderr).toBe("spawn crontab ENOENT");
      expect(r.stderr).not.toContain("secret-path");
    },
  );

  it("reports crontab timeout without echoing temp path arguments", async () => {
    const err: any = new Error("Command failed: crontab /tmp/ws-ckpt-cron-xyz/crontab\n");
    err.code = null;
    err.killed = true;
    err.signal = "SIGTERM";
    err.cmd = "crontab /tmp/ws-ckpt-cron-xyz/crontab";
    err.stdout = "";
    err.stderr = "";
    promisifiedMock.mockRejectedValue(err);

    const r = await runCrontab(["-"], { input: "0 * * * * true\n" });
    expect(r.exitCode).toBe(1);
    expect(r.stderr).toContain("SIGTERM");
    expect(r.stderr).not.toContain("ws-ckpt-cron-xyz");
  });

  it("round-trips non-UTF-8 crontab bytes losslessly", async () => {
    const raw = Buffer.from("0 * * * * /bin/true # \x80\n", "latin1");
    promisifiedMock.mockResolvedValue({ stdout: raw, stderr: Buffer.alloc(0) });
    const r = await runCrontab(["-l"]);
    expect(r.exitCode).toBe(0);
    expect(r.stdout).toBe("0 * * * * /bin/true # \udc80\n");
    expect(r.stderr).toBe("");

    promisifiedMock.mockResolvedValue({ stdout: Buffer.alloc(0), stderr: Buffer.alloc(0) });
    await runCrontab(["-"], { input: r.stdout });
    const written = vi.mocked(writeFileSync).mock.calls.at(-1)?.[1];
    expect(Buffer.isBuffer(written)).toBe(true);
    expect((written as Buffer).equals(raw)).toBe(true);

    const utf8 = "0 * * * * /bin/true # 测试\n";
    promisifiedMock.mockResolvedValue({ stdout: Buffer.from(utf8, "utf8"), stderr: Buffer.alloc(0) });
    const valid = await runCrontab(["-l"]);
    expect(valid.stdout).toBe(utf8);
  });
});
