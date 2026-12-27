import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { execFileSync } from "child_process";
import { resolve } from "path";

vi.mock("fs", () => ({
  mkdirSync: vi.fn(),
  rmdirSync: vi.fn(),
  accessSync: vi.fn(),
  statSync: vi.fn(),
  lstatSync: vi.fn(),
  realpathSync: { native: vi.fn() },
  constants: { X_OK: 1 },
}));

vi.mock("../commands.js", async (importOriginal) => ({
  ...await importOriginal<typeof import("../commands.js")>(),
  runCrontab: vi.fn(),
}));

import { accessSync, statSync, lstatSync, mkdirSync, realpathSync, rmdirSync } from "fs";
import { runCrontab } from "../commands.js";
import {
  LOCK_DIR,
  dedupeCronSchedules,
  trimCronPadding,
  validateCronExpr,
  parseSchedulesUpdate,
  CrontabManager,
  type CronSyncDiagnostics,
} from "../cron.js";

const mockRunCrontab = runCrontab as ReturnType<typeof vi.fn>;
const mockMkdirSync = mkdirSync as ReturnType<typeof vi.fn>;
const mockAccessSync = vi.mocked(accessSync);
const mockStatSync = vi.mocked(statSync);
const mockLstatSync = vi.mocked(lstatSync);

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubEnv("PATH", "/usr/bin:/bin");
  vi.mocked(realpathSync.native).mockReturnValue(Buffer.from("/launch/session"));
  mockMkdirSync.mockImplementation(() => undefined);
  mockAccessSync.mockImplementation(() => undefined);
  mockStatSync.mockReturnValue({ isFile: () => true } as ReturnType<typeof statSync>);
  mockLstatSync.mockImplementation(() => {
    throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
  });
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("validateCronExpr", () => {
  it("accepts valid 5-field expression", () => {
    expect(validateCronExpr("0 * * * *")).toBe(true);
  });

  it("strips whitespace", () => {
    expect(validateCronExpr("  0 * * * *  ")).toBe(true);
  });

  it("rejects too few fields", () => {
    expect(validateCronExpr("0 * * *")).toBe(false);
  });

  it("rejects too many fields", () => {
    expect(validateCronExpr("0 * * * * *")).toBe(false);
  });

  it("rejects empty string", () => {
    expect(validateCronExpr("")).toBe(false);
  });

  it("accepts complex expression", () => {
    expect(validateCronExpr("*/5 0-12 1,15 * 1-5")).toBe(true);
  });

  it.each([
    "0 * * * *\n",
    "0\n*\n*\n*\n*",
    "0\r*\r*\r*\r*",
    "0 * * * *%id",
  ])("rejects line breaks and percent in %j", (expr) => {
    expect(validateCronExpr(expr)).toBe(false);
  });

  it.each(["# 0 * * *", "PATH=/tmp 0 * * *", "0\u000b* * * *", "0\u007f * * * *"])(
    "rejects comment, assignment and control tokens in %j",
    (expr) => {
      // Comment/assignment fields cannot be recognized as plugin-owned
      // by CRON_JOB, so a schedule written from them could never be
      // listed or removed. Control tokens are rejected by validator
      // policy even where the ownership matcher would still match.
      expect(validateCronExpr(expr)).toBe(false);
    },
  );
});

describe("parseSchedulesUpdate", () => {
  it("keeps the first occurrence and removes legacy duplicates in one edit", () => {
    const a = "0 * * * *", b = "5 4 * * *";
    const old = [a, b, a];
    expect(parseSchedulesUpdate("set " + JSON.stringify([a, b, "  " + a + "  "]), [])).toEqual({ schedules: [a, b] });
    expect(parseSchedulesUpdate("remove " + a, old)).toEqual({ schedules: [b] });
    expect(parseSchedulesUpdate("add " + b, old)).toEqual({ schedules: [a, b] });
    expect(old).toEqual([a, b, a]);
  });

  it("add valid expression", () => {
    const r = parseSchedulesUpdate('add "0 * * * *"', []);
    expect("schedules" in r && r.schedules).toEqual(["0 * * * *"]);
  });

  it("add empty returns error", () => {
    const r = parseSchedulesUpdate("add", []);
    expect("error" in r).toBe(true);
  });

  it("add invalid returns error", () => {
    const r = parseSchedulesUpdate("add bad", []);
    expect("error" in r && r.error).toContain("Invalid cron");
  });

  it("add duplicate is idempotent", () => {
    const r = parseSchedulesUpdate('add "0 * * * *"', ["0 * * * *"]);
    expect("schedules" in r && r.schedules).toEqual(["0 * * * *"]);
  });

  it("remove existing", () => {
    const r = parseSchedulesUpdate("remove 0 * * * *", ["0 * * * *", "5 4 * * *"]);
    expect("schedules" in r && r.schedules).toEqual(["5 4 * * *"]);
  });

  it("remove missing returns error", () => {
    const r = parseSchedulesUpdate("remove 0 * * * *", []);
    expect("error" in r && r.error).toContain("not found");
  });

  it("remove empty returns error", () => {
    const r = parseSchedulesUpdate("remove", []);
    expect("error" in r).toBe(true);
  });

  it("set valid JSON array", () => {
    const r = parseSchedulesUpdate('set ["0 * * * *", "5 4 * * *"]', []);
    expect("schedules" in r && r.schedules).toEqual(["0 * * * *", "5 4 * * *"]);
  });

  it("set non-array returns error", () => {
    const r = parseSchedulesUpdate('set "0 * * * *"', []);
    expect("error" in r && r.error).toContain("JSON array");
  });

  it("set invalid cron in array returns error", () => {
    const r = parseSchedulesUpdate('set ["bad"]', []);
    expect("error" in r && r.error).toContain("Invalid cron");
  });

  it("set invalid JSON returns error", () => {
    const r = parseSchedulesUpdate("set not-json", []);
    expect("error" in r).toBe(true);
  });

  it("unknown action returns error", () => {
    const r = parseSchedulesUpdate("delete 0 * * * *", []);
    expect("error" in r && r.error).toContain("Unknown");
  });

  it("strips single quotes from value", () => {
    const r = parseSchedulesUpdate("add '0 * * * *'", []);
    expect("schedules" in r && r.schedules).toEqual(["0 * * * *"]);
  });

  it("rejects non-string entries in set", () => {
    const cases: Array<[string, string]> = [
      ['set [["0 * * * *"]]', "cronSchedules[0] must be a string; got array"],
      ['set [{"expr": "0 * * * *"}]', "cronSchedules[0] must be a string; got object"],
      ["set [12345]", "cronSchedules[0] must be a string; got number"],
      ["set [true]", "cronSchedules[0] must be a string; got boolean"],
      ['set ["0 * * * *", null]', "cronSchedules[1] must be a string; got null"],
    ];
    for (const [payload, expected] of cases) {
      const r = parseSchedulesUpdate(payload, []);
      expect("error" in r && r.error).toBe(expected);
    }
    expect(parseSchedulesUpdate('set ["bad"]', [])).toEqual({
      error: 'Invalid cron expression in array: "bad"',
    });
  });

  it("trims padded cron expressions and leading command whitespace", () => {
    const added = parseSchedulesUpdate('  add "  0 * * * *  "', []);
    expect("schedules" in added && added.schedules).toEqual(["0 * * * *"]);

    const deduped = parseSchedulesUpdate('add "0 * * * *"', "schedules" in added ? added.schedules : []);
    expect("schedules" in deduped && deduped.schedules).toEqual(["0 * * * *"]);

    const removed = parseSchedulesUpdate('  remove "  0 * * * *  "', ["0 * * * *"]);
    expect("schedules" in removed && removed.schedules).toEqual([]);

    const legacy = ["  0 * * * *  ", "\t5 4 * * *\t"];
    for (const expr of ["  0 * * * *  ", "0 * * * *", "\t0 * * * *\t"]) {
      expect(parseSchedulesUpdate(`add "${expr}"`, legacy)).toEqual({ schedules: legacy });
      expect(parseSchedulesUpdate(`remove "${expr}"`, legacy)).toEqual({ schedules: ["\t5 4 * * *\t"] });
    }
    expect(legacy).toEqual(["  0 * * * *  ", "\t5 4 * * *\t"]);

    const plain = "0 * * * *";
    const padded = "  0 * * * *  ";
    expect(parseSchedulesUpdate(`remove "${padded}"`, [plain, padded])).toEqual({ schedules: [plain] });
    expect(parseSchedulesUpdate(`remove "${plain}"`, [padded, plain])).toEqual({ schedules: [padded] });

    expect(parseSchedulesUpdate("set []", legacy)).toEqual({ schedules: [] });

    const replaced = parseSchedulesUpdate('  set ["  0 * * * *  ", "\\t5 4 * * *\\t"]', []);
    expect("schedules" in replaced && replaced.schedules).toEqual(["0 * * * *", "5 4 * * *"]);

    const blank = parseSchedulesUpdate('add "   "', []);
    expect("error" in blank && blank.error).toContain("add requires");
  });
});

// Literal job generated by the first plugin version, before the CLI switched to -s.
const legacyArgs = String.raw`checkpoint -w '/ws' -i "cron-$(date +\%s)" -m "scheduled snapshot" --metadata '{"auto":true,"type":"cron"}' >/dev/null 2>&1`;

describe("CrontabManager.sync", () => {
  it.each(["./app", "ws-abc123"])("rejects lossy cwd decoding for %s", async (workspace) => {
    // A string lookup would silently select the valid sibling /session-�.
    const raw = Buffer.concat([Buffer.from("/session-"), Buffer.from([0xff])]);
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
    vi.mocked(realpathSync.native).mockImplementation((_path, encoding: unknown) =>
      encoding === "buffer" ? raw : raw.toString("utf8"),
    );
    if (workspace === "ws-abc123") vi.stubEnv("PATH", "bin");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      expect(await CrontabManager.sync(workspace, ["5 4 * * *"])).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(warn).toHaveBeenCalledWith(expect.stringContaining("UTF-8"));
    } finally {
      warn.mockRestore();
    }
  });

  it("keeps a literal replacement character in a valid UTF-8 directory", async () => {
    vi.mocked(realpathSync.native).mockReturnValue(Buffer.from("/session-\ufffd"));
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
    expect(await CrontabManager.sync("./app", ["5 4 * * *"])).toBe(true);
    expect(mockRunCrontab.mock.calls[1][1].input).toContain("checkpoint -w '/session-\ufffd/./app'");
  });

  it("anchors a relative selector at the renamed launch directory", async () => {
    const fs = await vi.importActual<typeof import("fs")>("fs");
    const root = fs.mkdtempSync(resolve("node_modules", "cron-cwd-"));
    const old = resolve(root, "old");
    const moved = resolve(root, "moved");
    fs.mkdirSync(old);
    // Vitest worker threads cannot chdir. Capture both lookups after a real
    // rename in a child with its own cwd, then replay them at the fs boundary.
    try {
      const paths = JSON.parse(execFileSync(process.execPath, ["-e", `
        const fs = require("node:fs");
        const old = process.cwd();
        fs.renameSync(old, process.argv[1]);
        fs.mkdirSync(old);
        console.log(JSON.stringify([old, fs.realpathSync.native(".")]));
      `, moved], { cwd: old, encoding: "utf8" }));
      const cached = vi.spyOn(process, "cwd").mockReturnValue(paths[0]);
      try {
        vi.mocked(realpathSync.native).mockReturnValue(Buffer.from(paths[1]));
        vi.stubEnv("PATH", "bin");
        mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
        expect(await CrontabManager.sync("./app", ["5 4 * * *"])).toBe(true);
        const physical = fs.realpathSync(moved);
        expect(mockRunCrontab.mock.calls[1][1].input).toContain(
          `'${physical}/bin/ws-ckpt' checkpoint -w '${physical}/./app' -s`,
        );
        expect(realpathSync.native).toHaveBeenCalledWith(".", "buffer");
      } finally {
        cached.mockRestore();
      }
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it.each([
    ["relws", "/launch/session/relws"],
    ["./project", "/launch/session/./project"],
    ["./a\u0085b", "/launch/session/./a\u0085b"],
    ["ws-dir/project", "/launch/session/ws-dir/project"],
    ["ws-dir\\project", "/launch/session/ws-dir\\project"],
    ["./ws-abc", "/launch/session/./ws-abc"],
    ["alias/../live", "/launch/session/alias/../live"],
    ["a\\b", "/launch/session/a\\b"],
    [".", "/launch/session"],
    ["..", "/launch"],
    ["ws-abc123", "ws-abc123"],
    ["ws-abc123-2", "ws-abc123-2"],
    ["ws-project", "/launch/session/ws-project"],
    ["ws-abc", "/launch/session/ws-abc"],
    ["/project", "/project"],
  ])("keeps the CLI target for %s across resync and removal", async (selector, target) => {
    const other = `0 9 * * * ws-ckpt ${legacyArgs.replace("'/ws'", "'/other/project'")}\n`;
    const custom = `15 2 * * * ws-ckpt checkpoint -w '${selector}' -s nightly\n`;
    let installed = other + custom + `5 3 * * * ws-ckpt ${legacyArgs.replace("'/ws'", `'${selector}'`)}\n`;
    mockRunCrontab.mockImplementation(async (_args, opts) => {
      if (opts?.input !== undefined) installed = opts.input;
      return { exitCode: 0, stdout: installed, stderr: "" };
    });
    expect(await CrontabManager.listInstalled(selector)).toEqual(["5 3 * * *"]);
    for (let i = 0; i < 2; i++) {
      expect(await CrontabManager.sync(selector, ["5 4 * * *"])).toBe(true);
      expect(installed).toContain(`checkpoint -w '${target}' -s`);
      expect(await CrontabManager.listInstalled(selector)).toEqual(["5 4 * * *"]);
    }
    expect(await CrontabManager.remove(selector)).toBe(true);
    expect(installed).toBe(other + custom);
  });

  it.each(["", "   ", "\u0085", " \u0085 "])("rejects blank workspace %j before resolving it", async (selector) => {
    const diagnostics: CronSyncDiagnostics = {
      lockError: { kind: "timeout", lockPath: "/previous", message: "previous timeout" },
    };
    expect(await CrontabManager.sync(selector, ["5 4 * * *"], { diagnostics })).toBe(false);
    expect(diagnostics.lockError).toBeUndefined();
    expect(mockMkdirSync).not.toHaveBeenCalled();
    expect(realpathSync.native).not.toHaveBeenCalled();
    expect(mockRunCrontab).not.toHaveBeenCalled();
  });

  it.each(["/bad\nname", "/bad\\%name", ""])("leaves the table untouched for unusable cwd %j", async (dir) => {
    vi.mocked(realpathSync.native).mockImplementation(() => {
      if (!dir) throw new Error("cwd unavailable");
      return Buffer.from(dir);
    });
    expect(await CrontabManager.sync("./project", ["5 4 * * *"])).toBe(false);
    expect(mockRunCrontab).not.toHaveBeenCalled();
  });

  it("replaces old entries and adds new", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: `0 * * * * ws-ckpt ${legacyArgs}\n# comment\n`, stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    const result = await CrontabManager.sync("/ws", ["5 4 * * *"]);
    expect(result).toBe(true);
    const writeCall = mockRunCrontab.mock.calls[1];
    const input = writeCall[1].input;
    expect(input).toContain("5 4 * * *");
    expect(input).toContain("# comment");
    expect(input).not.toContain("0 * * * * ws-ckpt");
  });

  it("preserves custom jobs through list, sync and remove for the same workspace", async () => {
    const custom = [
      "15 2 * * * /usr/bin/ws-ckpt checkpoint -w '/ws' -s nightly",
      `# 0 * * * * ws-ckpt ${legacyArgs}`,
      `0 * * * * /usr/bin/flock /tmp/nightly ws-ckpt ${legacyArgs}`,
      `0 * * * * /opt/my-ws-ckpt ${legacyArgs}`,
    ].join("\n") + "\n";
    let installed = custom + `0 * * * * ws-ckpt ${legacyArgs}\n`;
    mockRunCrontab.mockImplementation(async (_args, opts) => {
      if (opts?.input !== undefined) installed = opts.input;
      return { exitCode: 0, stdout: installed, stderr: "" };
    });
    expect(await CrontabManager.listInstalled("/ws")).toEqual(["0 * * * *"]);
    expect(await CrontabManager.sync("/ws", ["30 1 * * *"])).toBe(true);
    expect(await CrontabManager.listInstalled("/ws")).toEqual(["30 1 * * *"]);
    expect(await CrontabManager.remove("/ws")).toBe(true);
    expect(installed).toBe(custom);
  });

  it("returns false when readCrontab fails", async () => {
    mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "error" });
    expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(false);
  });

  it("handles no crontab for user", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 1, stdout: "", stderr: "no crontab for user" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(true);
  });
});

describe("cron executable discovery", () => {
  beforeEach(() => {
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
  });

  it.each(["/usr/bin", "/usr/local/bin", "/opt/anolisa/bin"])(
    "records the executable from %s rather than a fixed install prefix",
    async (directory) => {
      vi.stubEnv("PATH", `/missing:${directory}`);
      mockAccessSync.mockImplementation((path) => {
        if (path === "/missing/ws-ckpt") throw new Error("not found");
      });
      expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(true);
      expect(mockRunCrontab.mock.calls[1][1].input).toContain(
        `0 * * * * '${directory}/ws-ckpt' checkpoint`,
      );
      expect(mockAccessSync).toHaveBeenCalledWith(`${directory}/ws-ckpt`, 1);
    },
  );

  it("fails without touching the crontab when no executable is available", async () => {
    mockAccessSync.mockImplementation(() => { throw new Error("not found"); });
    expect(await CrontabManager.syncWithRetry("/ws", ["0 * * * *"])).toBe(false);
    expect(mockRunCrontab).not.toHaveBeenCalled();
    expect(mockRmdirSync).toHaveBeenCalledTimes(3);
  });

  it.each(["/opt/bad\npath", "/opt/bad\rpath", "/opt/100%"])(
    "rejects cron-unsafe executable path %j before reading or writing",
    async (directory) => {
      vi.stubEnv("PATH", directory);
      expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
    },
  );

  it("removes schedules without requiring the CLI to remain installed", async () => {
    mockAccessSync.mockImplementation(() => { throw new Error("uninstalled"); });
    mockRunCrontab.mockResolvedValueOnce({
      exitCode: 0, stdout: `0 * * * * '/usr/bin/ws-ckpt' ${legacyArgs}\n# keep\n`, stderr: "",
    });
    expect(await CrontabManager.remove("/ws")).toBe(true);
    expect(mockAccessSync).not.toHaveBeenCalled();
    expect(mockRunCrontab.mock.calls[1][1].input).toBe("# keep\n");
  });

  it("replaces legacy entries and remains idempotent after quoting the binary", async () => {
    let installed = `0 * * * * /usr/local/bin/ws-ckpt ${legacyArgs}\n` +
      "5 * * * * ws-ckpt checkpoint -w /other\n# keep\n";
    mockRunCrontab.mockImplementation(async (_args, opts) => {
      if (opts?.input !== undefined) installed = opts.input;
      return { exitCode: 0, stdout: installed, stderr: "" };
    });
    expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(true);
    const first = installed;
    expect(first).not.toContain("/usr/local/bin/ws-ckpt");
    expect(first).toContain("5 * * * * ws-ckpt checkpoint -w /other\n# keep\n");
    expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(true);
    expect(installed).toBe(first);
    expect(await CrontabManager.listInstalled("/ws")).toEqual(["0 * * * *"]);
  });

  it("recognizes both plugins' launcher quoting after an install path change", async () => {
    const launchers = [String.raw`'/opt/alice'\''s bin/ws-ckpt'`, `'/opt/alice'"'"'s bin/ws-ckpt'`];
    const installed = launchers.map((binary, i) => `${i} * * * * ${binary} ${legacyArgs}`).join("\n");
    mockRunCrontab.mockResolvedValueOnce({ exitCode: 0, stdout: installed, stderr: "" });
    expect(await CrontabManager.listInstalled("/ws")).toEqual(["0 * * * *", "1 * * * *"]);
  });

  it("keeps single-quoted workspace paths idempotent and isolated from prefix workspaces", async () => {
    const wsQuoted = "/tmp/alice's-project";
    const wsPrefix = "/tmp/alice";
    let installed = "";
    mockRunCrontab.mockImplementation(async (_args, opts) => {
      if (opts?.input !== undefined) installed = opts.input;
      return { exitCode: 0, stdout: installed, stderr: "" };
    });

    expect(await CrontabManager.sync(wsQuoted, ["0 * * * *"])).toBe(true);
    const first = installed;
    expect(await CrontabManager.sync(wsQuoted, ["0 * * * *"])).toBe(true);
    expect(installed).toBe(first);
    expect(await CrontabManager.listInstalled(wsQuoted)).toEqual(["0 * * * *"]);
    expect(await CrontabManager.listInstalled(wsPrefix)).toEqual([]);

    // Removing the prefix workspace must not clobber the apostrophe workspace's entry.
    expect(await CrontabManager.remove(wsPrefix)).toBe(true);
    expect(installed).toBe(first);

    // Removing the apostrophe workspace must cleanly delete its own entry.
    expect(await CrontabManager.remove(wsQuoted)).toBe(true);
    expect(installed).toBe("");
  });

  it("escapes % in workspace paths for Vixie cron and stays idempotent", async () => {
    const wsPercent = "/tmp/100%done/a'%b";
    let installed = "";
    mockRunCrontab.mockImplementation(async (_args, opts) => {
      if (opts?.input !== undefined) installed = opts.input;
      return { exitCode: 0, stdout: installed, stderr: "" };
    });

    expect(await CrontabManager.sync(wsPercent, ["0 * * * *"])).toBe(true);
    const line = installed.trim();
    // Every % in the crontab line must be escaped with a preceding backslash.
    expect(line).not.toMatch(/(?<!\\)%/);
    expect(await CrontabManager.listInstalled(wsPercent)).toEqual(["0 * * * *"]);
    expect(await CrontabManager.sync(wsPercent, ["0 * * * *"])).toBe(true);
    expect(installed.trim()).toBe(line);
    expect(await CrontabManager.remove(wsPercent)).toBe(true);
    expect(installed).toBe("");
  });

  it.each([1, 2, 3])(
    "fails closed for %i literal backslash(es) before % in the workspace",
    async (backslashes) => {
      // Cron pairs backslashes before %, so neither an odd nor an even run can
      // be escaped into the original path; refuse instead of reporting success.
      const workspace = `/tmp/a${"\\".repeat(backslashes)}%b`;
      expect(await CrontabManager.sync(workspace, ["0 * * * *"])).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["remove", (ws: string) => CrontabManager.remove(ws)],
    ["empty sync", (ws: string) => CrontabManager.sync(ws, [])],
  ])(
    "%s still cleans up an owned entry for a backslash-percent workspace",
    async (_name, cleanup) => {
      // An entry an earlier revision installed for such a path stays
      // removable; only installing new lines for it is refused.
      const workspace = "/tmp/a\\%b";
      const owned =
        `0 * * * * /usr/bin/ws-ckpt checkpoint -w '/tmp/a\\\\%b' -s "cron-$(date +\\%s)"` +
        ` -m "scheduled snapshot" --metadata '{"auto":true,"type":"cron"}' >/dev/null 2>&1`;
      const unrelated = "5 4 * * * /usr/bin/backup";
      let installed = `${owned}\n${unrelated}\n`;
      mockRunCrontab.mockImplementation(async (_args, opts) => {
        if (opts?.input !== undefined) installed = opts.input;
        return { exitCode: 0, stdout: installed, stderr: "" };
      });

      expect(await CrontabManager.listInstalled(workspace)).toEqual(["0 * * * *"]);
      expect(await cleanup(workspace)).toBe(true);
      expect(installed).toBe(`${unrelated}\n`);
    },
  );

  it.each(["# 0 * * *", "PATH=/tmp 0 * * *", "not-a-cron"])(
    "fails closed on unownable schedule %j before touching crontab",
    async (schedule) => {
      expect(await CrontabManager.sync("/ws", [schedule])).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
    },
  );

  it("fails closed when a schedule contains % before reading or writing crontab", async () => {
    expect(await CrontabManager.sync("/ws", ["0 * * * *%id"])).toBe(false);
    expect(mockRunCrontab).not.toHaveBeenCalled();
  });

  it("executes a discovered launcher with a restricted cron PATH and literal shell characters", async () => {
    const fs = await vi.importActual<typeof import("fs")>("fs");
    const directory = fs.mkdtempSync(resolve("node_modules", "cron-launcher-"));
    const bindir = `${directory}/owner's bin;$literal`;
    const launcher = `${bindir}/ws-ckpt`;
    const target = `${directory}/release-cli`;
    const workspace = "/workspace with spaces";
    try {
      fs.mkdirSync(bindir);
      fs.writeFileSync(target, "#!/bin/sh\nprintf '%s\\n' \"$@\"\n", { mode: 0o755 });
      fs.symlinkSync(target, launcher);
      vi.stubEnv("PATH", bindir);
      mockAccessSync.mockImplementation(fs.accessSync);
      mockStatSync.mockImplementation(fs.statSync);
      expect(await CrontabManager.sync(workspace, ["0 * * * *"])).toBe(true);
      const line: string = mockRunCrontab.mock.calls[1][1].input.trim();
      expect(line).not.toContain(target);
      const command = line.replace(/^\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+/, "")
        .replace(/ >\/dev\/null 2>&1$/, "").replace(/\\%/g, "%");
      const output = execFileSync("/bin/sh", ["-c", command], {
        encoding: "utf-8", env: { PATH: "/usr/bin:/bin" },
      });
      expect(output.split("\n")).toEqual([
        "checkpoint", "-w", workspace, "-s", expect.stringMatching(/^cron-\d+$/),
        "-m", "scheduled snapshot", "--metadata", '{"auto":true,"type":"cron"}', "",
      ]);
    } finally {
      fs.rmSync(directory, { recursive: true, force: true });
    }
  });
});

describe("CrontabManager.remove", () => {
  it("removes all entries for workspace", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: `0 * * * * ws-ckpt ${legacyArgs}\nother\n`, stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    expect(await CrontabManager.remove("/ws")).toBe(true);
    const input = mockRunCrontab.mock.calls[1][1].input;
    expect(input).toContain("other");
    expect(input).not.toContain("ws-ckpt");
  });
});

describe("CrontabManager.syncWithRetry", () => {
  it("returns true on first success", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    expect(await CrontabManager.syncWithRetry("/ws", ["0 * * * *"])).toBe(true);
  });

  it("returns false after all retries fail", async () => {
    mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "error" });
    expect(await CrontabManager.syncWithRetry("/ws", ["0 * * * *"], 2)).toBe(false);
  });
});

describe("CrontabManager.removeWithRetry", () => {
  it("delegates to syncWithRetry", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    expect(await CrontabManager.removeWithRetry("/ws")).toBe(true);
  });
});

describe("CrontabManager.migrate", () => {
  it("skips remove for same workspace", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    const warnings = await CrontabManager.migrate("/ws", "/ws", ["0 * * * *"]);
    expect(warnings).toEqual([]);
  });

  it("warns when remove fails", async () => {
    mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "error" });
    const warnings = await CrontabManager.migrate("/old", "/new", []);
    expect(warnings.length).toBe(1);
    expect(warnings[0]).toContain("Failed to remove");
  });

  it("warns when install fails", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" })
      .mockResolvedValue({ exitCode: 2, stdout: "", stderr: "error" });

    const warnings = await CrontabManager.migrate("/old", "/new", ["0 * * * *"]);
    expect(warnings.some((w) => w.includes("Failed to install"))).toBe(true);
  });

  it("no warnings when no schedules", async () => {
    mockRunCrontab
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" })
      .mockResolvedValueOnce({ exitCode: 0, stdout: "", stderr: "" });

    const warnings = await CrontabManager.migrate("/old", "/new", []);
    expect(warnings).toEqual([]);
  });

  it.each([
    { latestSchedules: ["15 * * * *"], enabled: true },
    { latestSchedules: [], enabled: false },
  ])("retains a newer schedule update when migration waits for the cron lock (%j)", async ({ latestSchedules, enabled }) => {
    vi.useFakeTimers();
    let markReading!: () => void;
    let finishRead!: () => void;
    const reading = new Promise<void>((resolve) => { markReading = resolve; });
    const readGate = new Promise<void>((resolve) => { finishRead = resolve; });
    let locked = false;
    let firstRead = true;
    vi.stubEnv("PATH", "/usr/bin");
    const unrelated = "30 3 * * * /usr/bin/true";
    const oldJob = `0 * * * * ws-ckpt ${legacyArgs.replace("'/ws'", "'/old'")}`;
    let table = `${unrelated}\n${oldJob}\n`;

    mockMkdirSync.mockImplementation(() => {
      if (locked) throw Object.assign(new Error("lock already held"), { code: "EEXIST" });
      locked = true;
    });
    mockRmdirSync.mockImplementation(() => { locked = false; });
    mockRunCrontab.mockImplementation(async (args: string[], opts?: { input?: string }) => {
      if (args[0] === "-l") {
        if (firstRead) {
          firstRead = false;
          markReading();
          await readGate;
        }
        return { exitCode: 0, stdout: table, stderr: "" };
      }
      table = opts?.input ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    try {
      const currentSync = CrontabManager.syncWithRetry("/other", []);
      await reading;
      const migration = CrontabManager.migrate("/old", "/new", ["0 * * * *"]);
      finishRead();
      expect(await currentSync).toBe(true);

      const update = CrontabManager.syncWithRetry("/new", latestSchedules);
      await vi.advanceTimersByTimeAsync(50);
      expect(await migration).toEqual([]);
      expect(await update).toBe(true);
      expect(table).toContain(unrelated);
      expect(table).not.toContain("0 * * * *");
      if (enabled) {
        expect(table).toContain("15 * * * *");
        expect(table).toContain("'/new'");
      } else {
        expect(table).toBe(`${unrelated}\n`);
      }
    } finally {
      vi.useRealTimers();
      mockMkdirSync.mockReset();
      mockRmdirSync.mockReset();
      mockRunCrontab.mockReset();
    }
  });
});

describe("CrontabManager.listInstalled", () => {
  it("returns cron expressions for matching workspace", async () => {
    const line = `0 * * * * ws-ckpt ${legacyArgs}`;
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: line + "\n", stderr: "" });

    const result = await CrontabManager.listInstalled("/ws");
    expect(result).toEqual(["0 * * * *"]);
  });

  it("keeps all five fields when the line is indented", async () => {
    const line = `  0 2 * * 1 ws-ckpt ${legacyArgs}`;
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: line + "\n", stderr: "" });

    expect(await CrontabManager.listInstalled("/ws")).toEqual(["0 2 * * 1"]);
  });

  it("returns empty for no match", async () => {
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "other line\n", stderr: "" });
    expect(await CrontabManager.listInstalled("/ws")).toEqual([]);
  });

  it("returns empty when readCrontab fails", async () => {
    mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "error" });
    expect(await CrontabManager.listInstalled("/ws")).toEqual([]);
  });
});

describe("cron line-break guard", () => {
  it("sync fails closed on a newline workspace without touching the crontab", async () => {
    const ok = await CrontabManager.sync(
      "/tmp/legit\n* * * * * touch /tmp/pwned",
      ["0 * * * *"],
    );
    expect(ok).toBe(false);
    expect(mockRunCrontab).not.toHaveBeenCalled();
  });

  it("sync fails closed on a newline schedule without touching the crontab", async () => {
    const ok = await CrontabManager.sync("/ws", ["*\n* * * * *"]);
    expect(ok).toBe(false);
    expect(mockRunCrontab).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// withLock ownership (appended)
// ---------------------------------------------------------------------------

const mockRmdirSync = rmdirSync as ReturnType<typeof vi.fn>;

describe("withLock ownership", () => {
  it("the owner removes the lock after the operation", async () => {
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

    expect(await CrontabManager.sync("/ws", [])).toBe(true);
    expect(mockRmdirSync).toHaveBeenCalledTimes(1);
  });

  it("a timed-out caller must not evict the current holder's lock", async () => {
    vi.useFakeTimers();
    try {
      // The lock directory exists and its owner never releases it.
      mockMkdirSync.mockImplementation(() => {
        const e = new Error("EEXIST") as NodeJS.ErrnoException;
        e.code = "EEXIST";
        throw e;
      });
      mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

      const pending = CrontabManager.sync("/ws", []);
      await vi.advanceTimersByTimeAsync(5100);
      // A contender must never read or rewrite the crontab without ownership.
      expect(await pending).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      // But the caller never owned the lock, so it must not remove it —
      // doing so would admit a third writer while the holder still runs.
      expect(mockRmdirSync).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a caller blocked by a non-contention error also leaves the lock alone", async () => {
    vi.useFakeTimers();
    try {
      mockMkdirSync.mockImplementation(() => {
        const e = new Error("EACCES") as NodeJS.ErrnoException;
        e.code = "EACCES";
        throw e;
      });
      mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

      const pending = CrontabManager.sync("/ws", []);
      await vi.advanceTimersByTimeAsync(5100);
      expect(await pending).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(mockMkdirSync).toHaveBeenCalledTimes(1);
      expect(mockRmdirSync).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("withLock recovery", () => {
  it("waits for the owner to release before touching the crontab", async () => {
    vi.useFakeTimers();
    try {
      mockMkdirSync.mockImplementationOnce(() => {
        throw Object.assign(new Error("busy"), { code: "EEXIST" });
      });
      mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
      const pending = CrontabManager.sync("/ws", []);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(50);
      expect(await pending).toBe(true);
      expect(mockRunCrontab).toHaveBeenCalledTimes(2);
      expect(mockRmdirSync).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("releases its own lock when the operation throws", async () => {
    mockRunCrontab.mockRejectedValueOnce(new Error("spawn failed"));
    await expect(CrontabManager.sync("/ws", [])).rejects.toThrow(
      "spawn failed",
    );
    expect(mockRmdirSync).toHaveBeenCalledTimes(1);

    // A thrown operation must not prevent later calls from taking the lock.
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
    await expect(CrontabManager.syncWithRetry("/ws", [])).resolves.toBe(true);
    expect(mockRmdirSync).toHaveBeenCalledTimes(2);
  });

  it("uses the coordinated per-user lockdir path with 0o700 mode so legacy lock files never block sync", async () => {
    const uid = typeof process.getuid === "function" ? process.getuid() : "user";
    expect(LOCK_DIR).toMatch(new RegExp(`ws-ckpt-cron-${uid}\\.lockdir$`));
    expect(LOCK_DIR).not.toMatch(/ws-ckpt-cron\.lock$/);

    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });
    expect(await CrontabManager.sync("/ws", [])).toBe(true);
    expect(mockMkdirSync).toHaveBeenCalledWith(LOCK_DIR, { mode: 0o700 });
    expect(mockRmdirSync).toHaveBeenCalledWith(LOCK_DIR);
  });
});

describe("withLock failure diagnostics", () => {
  it("timeout logs and reports exact lockdir path and rmdir recovery without evicting foreign lock", async () => {
    vi.useFakeTimers();
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });
      mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

      const diagnostics: CronSyncDiagnostics = {};
      const pending = CrontabManager.sync("/ws", ["0 * * * *"], { diagnostics });
      await vi.advanceTimersByTimeAsync(5100);

      expect(await pending).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(mockRmdirSync).not.toHaveBeenCalled();

      expect(diagnostics.lockError).toBeDefined();
      expect(diagnostics.lockError?.kind).toBe("timeout");
      expect(diagnostics.lockError?.lockPath).toBe(LOCK_DIR);
      expect(diagnostics.lockError?.osError).toBeUndefined();
      expect(diagnostics.lockError?.message).toContain("Timed out acquiring cron lock directory");
      expect(diagnostics.lockError?.message).toContain(LOCK_DIR);
      expect(diagnostics.lockError?.message).toContain("Confirm no live holder process is running");
      expect(diagnostics.lockError?.message).toContain(`\`rmdir ${LOCK_DIR}\``);
      expect(diagnostics.lockError?.message).not.toContain("crontab -e");

      expect(warnSpy).toHaveBeenCalledTimes(1);
      expect(warnSpy.mock.calls[0][0]).toContain(LOCK_DIR);
      expect(warnSpy.mock.calls[0][0]).toContain(`\`rmdir ${LOCK_DIR}\``);
    } finally {
      warnSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("non-directory lock path reports rm recovery instead of rmdir", async () => {
    vi.useFakeTimers();
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });
      mockLstatSync.mockReturnValue({
        isDirectory: () => false,
        isSymbolicLink: () => false,
        isFile: () => true,
      } as ReturnType<typeof statSync>);
      mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

      const diagnostics: CronSyncDiagnostics = {};
      const pending = CrontabManager.sync("/ws", ["0 * * * *"], { diagnostics });
      await vi.advanceTimersByTimeAsync(5100);

      expect(await pending).toBe(false);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(diagnostics.lockError?.kind).toBe("timeout");
      expect(diagnostics.lockError?.message).toContain("regular file");
      expect(diagnostics.lockError?.message).toContain("not a directory");
      expect(diagnostics.lockError?.message).toContain(`\`rm ${LOCK_DIR}\``);
      expect(diagnostics.lockError?.message).not.toContain(`\`rmdir`);
      expect(warnSpy.mock.calls[0][0]).toContain(`\`rm ${LOCK_DIR}\``);
    } finally {
      warnSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it.each([
    { code: "EACCES", message: "permission denied", expectedDetail: "EACCES: permission denied" },
    { code: "EROFS", message: "read-only file system", expectedDetail: "EROFS: read-only file system" },
    { code: "EACCES", message: "EACCES", expectedDetail: "EACCES" },
    { code: "EPERM", message: "", expectedDetail: "EPERM" },
  ])(
    "non-contention OS error ($code / $message) fails immediately with lockdir path, error detail, and recovery step",
    async ({ code, message, expectedDetail }) => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      try {
        mockMkdirSync.mockImplementation(() => {
          throw Object.assign(new Error(message), { code });
        });
        mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

        const diagnostics: CronSyncDiagnostics = {};
        expect(await CrontabManager.sync("/ws", ["0 * * * *"], { diagnostics })).toBe(false);
        expect(mockMkdirSync).toHaveBeenCalledTimes(1);
        expect(mockRmdirSync).not.toHaveBeenCalled();
        expect(mockRunCrontab).not.toHaveBeenCalled();

        expect(diagnostics.lockError).toBeDefined();
        expect(diagnostics.lockError?.kind).toBe("os_error");
        expect(diagnostics.lockError?.lockPath).toBe(LOCK_DIR);
        expect(diagnostics.lockError?.osError).toBe(expectedDetail);
        expect(diagnostics.lockError?.message).toContain(
          `Failed to create cron lock directory ${LOCK_DIR} (${expectedDetail})`,
        );
        expect(diagnostics.lockError?.message).toContain(
          "confirming no live holder process is running",
        );
        expect(diagnostics.lockError?.message).toContain(`\`rmdir ${LOCK_DIR}\``);
        expect(diagnostics.lockError?.message).not.toContain("crontab -e");

        expect(warnSpy).toHaveBeenCalledTimes(1);
        expect(warnSpy.mock.calls[0][0]).toContain(LOCK_DIR);
        expect(warnSpy.mock.calls[0][0]).toContain(expectedDetail);
        expect(warnSpy.mock.calls[0][0]).toContain(`\`rmdir ${LOCK_DIR}\``);
      } finally {
        warnSpy.mockRestore();
      }
    },
  );

  it("syncWithRetry stops early on lock failures but still retries crontab command failures", async () => {
    vi.useFakeTimers();
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      // Non-contention OS error fails on attempt 1 without retrying 3 times.
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("permission denied"), { code: "EACCES" });
      });
      const osDiag: CronSyncDiagnostics = {};
      expect(await CrontabManager.syncWithRetry("/ws", ["0 * * * *"], 3, { diagnostics: osDiag })).toBe(false);
      expect(mockMkdirSync).toHaveBeenCalledTimes(1);
      expect(osDiag.lockError?.kind).toBe("os_error");

      // Timeout fails after one wait window instead of burning 3 x 5s.
      mockMkdirSync.mockReset();
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });
      const timeoutDiag: CronSyncDiagnostics = {};
      const pendingTimeout = CrontabManager.syncWithRetry("/ws", ["0 * * * *"], 3, { diagnostics: timeoutDiag });
      await vi.advanceTimersByTimeAsync(5100);
      expect(await pendingTimeout).toBe(false);
      expect(timeoutDiag.lockError?.kind).toBe("timeout");
      // 1 initial attempt + 100 poll retries (5000ms / 50ms) = 101 calls, not 303.
      expect(mockMkdirSync).toHaveBeenCalledTimes(101);

      // Crontab failure (lock acquired) still retries all 3 times with no lockError or lock warning.
      warnSpy.mockClear();
      mockMkdirSync.mockImplementation(() => undefined);
      mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "crontab failed" });
      const crontabDiag: CronSyncDiagnostics = {};
      expect(await CrontabManager.syncWithRetry("/ws", ["0 * * * *"], 3, { diagnostics: crontabDiag })).toBe(false);
      expect(mockRunCrontab).toHaveBeenCalledTimes(3);
      expect(crontabDiag.lockError).toBeUndefined();
      expect(warnSpy).not.toHaveBeenCalled();
    } finally {
      warnSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("migrate surfaces lock timeout diagnostics instead of crontab -e / manual retry advice", async () => {
    vi.useFakeTimers();
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });

      const pending = CrontabManager.migrate("/old", "/new", ["0 * * * *"]);
      // Two operations in migrate (remove old + install new), each fails after one 5s window.
      await vi.advanceTimersByTimeAsync(10_500);
      const warnings = await pending;

      expect(warnings).toHaveLength(2);
      expect(warnings[0]).toContain("Failed to remove cron entries for old workspace /old");
      expect(warnings[1]).toContain("Failed to install cron entries for /new");
      for (const warning of warnings) {
        expect(warning).toContain(LOCK_DIR);
        expect(warning).toContain("Timed out acquiring cron lock directory");
        expect(warning).toContain("Confirm no live holder process is running");
        expect(warning).toContain(`\`rmdir ${LOCK_DIR}\``);
        expect(warning).not.toContain("crontab -e");
        expect(warning).not.toContain("manual retry");
      }
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(mockRmdirSync).not.toHaveBeenCalled();
    } finally {
      warnSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("migrate surfaces non-contention OS error diagnostics", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("read-only file system"), { code: "EROFS" });
      });

      const warnings = await CrontabManager.migrate("/old", "/new", ["0 * * * *"]);
      expect(warnings).toHaveLength(2);
      for (const warning of warnings) {
        expect(warning).toContain(LOCK_DIR);
        expect(warning).toContain("EROFS: read-only file system");
        expect(warning).toContain(`\`rmdir ${LOCK_DIR}\``);
        expect(warning).not.toContain("crontab -e");
        expect(warning).not.toContain("manual retry");
      }
      expect(mockRunCrontab).not.toHaveBeenCalled();
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("migrate keeps crontab-command warnings distinct from lock diagnostics", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "crontab error" });

      const warnings = await CrontabManager.migrate("/old", "/new", ["0 * * * *"]);
      expect(warnings).toHaveLength(2);
      expect(warnings[0]).toContain("crontab -e");
      expect(warnings[1]).toContain("manual retry");
      for (const warning of warnings) {
        expect(warning).not.toContain(LOCK_DIR);
        expect(warning).not.toContain("rmdir");
        expect(warning).not.toContain("cron lock directory");
      }
      expect(warnSpy).not.toHaveBeenCalled();
    } finally {
      warnSpy.mockRestore();
    }
  });
});

describe("dedupeCronSchedules and CrontabManager.sync deduplication", () => {
  it("trims only leading/trailing spaces and tabs without stripping newlines", () => {
    expect(trimCronPadding("  \t0 * * * *\t  ")).toBe("0 * * * *");
    expect(trimCronPadding("0 * * * *\n")).toBe("0 * * * *\n");
    expect(trimCronPadding("\r0 * * * *")).toBe("\r0 * * * *");
  });

  it("deduplicates schedules by space/tab-trimmed expression while preserving first-seen order", () => {
    expect(
      dedupeCronSchedules([
        "  30 2 * * *  ",
        "0 * * * *",
        "\t30 2 * * *\t",
        "15 4 * * 1-5",
        "0 * * * *",
      ]),
    ).toEqual(["30 2 * * *", "0 * * * *", "15 4 * * 1-5"]);
  });

  it("CrontabManager.sync emits each normalized schedule once in first-seen order", async () => {
    let written = "";
    mockRunCrontab.mockImplementation(async (args: string[], options?: { input?: string }) => {
      if (args[0] === "-l") {
        return { exitCode: 1, stdout: "", stderr: "no crontab for user" };
      }
      written = options?.input ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    const ok = await CrontabManager.sync("/my/ws", [
      "  0 * * * *  ",
      "30 2 * * *",
      "0 * * * *",
      "\t30 2 * * *\t",
      "45 5 * * 1-5",
    ]);
    expect(ok).toBe(true);
    const lines = written.trim().split("\n");
    expect(lines).toHaveLength(3);
    expect(lines[0]).toMatch(/^0 \* \* \* \* /);
    expect(lines[1]).toMatch(/^30 2 \* \* \* /);
    expect(lines[2]).toMatch(/^45 5 \* \* 1-5 /);
  });

  it("CrontabManager.sync replaces existing duplicates and preserves unrelated crontab lines", async () => {
    const existing = [
      "# user backup job",
      "10 3 * * * /usr/local/bin/backup.sh",
      '0 * * * * /usr/bin/ws-ckpt checkpoint -w \'/my/ws\' -s "cron-$(date +\\%s)" -m "scheduled snapshot" --metadata \'{"auto":true,"type":"cron"}\' >/dev/null 2>&1',
      '0 * * * * /usr/bin/ws-ckpt checkpoint -w \'/my/ws\' -s "cron-$(date +\\%s)" -m "scheduled snapshot" --metadata \'{"auto":true,"type":"cron"}\' >/dev/null 2>&1',
    ].join("\n") + "\n";
    let written = "";
    mockRunCrontab.mockImplementation(async (args: string[], options?: { input?: string }) => {
      if (args[0] === "-l") {
        return { exitCode: 0, stdout: existing, stderr: "" };
      }
      written = options?.input ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    const ok = await CrontabManager.sync("/my/ws", ["  0 * * * *  ", "0 * * * *"]);
    expect(ok).toBe(true);
    const lines = written.trim().split("\n");
    expect(lines).toHaveLength(3);
    expect(lines[0]).toBe("# user backup job");
    expect(lines[1]).toBe("10 3 * * * /usr/local/bin/backup.sh");
    expect(lines[2]).toMatch(/^0 \* \* \* \* /);
  });
});

describe("CrontabManager CRLF managed lines", () => {
  const managed = `0 * * * * ws-ckpt ${legacyArgs}`;

  it("lists and removes a managed line converted to CRLF", async () => {
    const unrelated = "15 3 * * * /bin/true # legacy\r0 1 * * * /bin/false";
    const crontab = `${unrelated}\n${managed}\r\n`;
    let written = "";
    mockRunCrontab.mockImplementation(async (args: string[], options?: { input?: string }) => {
      if (args[0] === "-l") return { exitCode: 0, stdout: crontab, stderr: "" };
      written = options?.input ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    expect(await CrontabManager.listInstalled("/ws")).toEqual(["0 * * * *"]);
    expect(await CrontabManager.remove("/ws")).toBe(true);
    expect(written).toBe(`${unrelated}\n`);
  });

  it("does not duplicate a managed line converted to CRLF on sync", async () => {
    let written = "";
    mockRunCrontab.mockImplementation(async (args: string[], options?: { input?: string }) => {
      if (args[0] === "-l") return { exitCode: 0, stdout: `${managed}\r\n`, stderr: "" };
      written = options?.input ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    expect(await CrontabManager.sync("/ws", ["0 * * * *"])).toBe(true);
    expect(written.trim().split("\n")).toHaveLength(1);
    expect(written).not.toContain("\r");
  });
});
