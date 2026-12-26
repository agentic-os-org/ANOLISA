import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  chmodSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { resolve } from "node:path";
import {
  buildTraceContext,
  callAgentSecCli,
  recordOpenClawObservability,
  truncateApprovalText,
  type TraceContext,
  _resetCliMock,
  _setCliMock,
  _setExecFileMock,
} from "../../src/utils.js";
import { compactRecord } from "../../src/helpers/observability/helpers.js";

const _validTraceContextTypeCheck: TraceContext = {
  agent_name: "openclaw",
  trace_id: "trace-1",
  session_id: "session-1",
  run_id: "run-1",
  call_id: "call-1",
  tool_call_id: "tool-1",
};

// @ts-expect-error TraceContext intentionally rejects non-canonical keys.
const _invalidTraceContextTypeCheck: TraceContext = { sessionId: "session-1" };

describe("utils", () => {
  const originalPath = process.env.PATH;
  const originalCapturePath = process.env.AGENT_SEC_ARG_CAPTURE_PATH;
  const tempDirs: string[] = [];

  afterEach(() => {
    _resetCliMock();
    if (originalPath === undefined) {
      delete process.env.PATH;
    } else {
      process.env.PATH = originalPath;
    }
    if (originalCapturePath === undefined) {
      delete process.env.AGENT_SEC_ARG_CAPTURE_PATH;
    } else {
      process.env.AGENT_SEC_ARG_CAPTURE_PATH = originalCapturePath;
    }
    for (const dir of tempDirs.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  for (const length of [0, 255, 256]) {
    it(`leaves approval text of length ${length} unchanged`, () => {
      const text = "a".repeat(length);
      assert.equal(truncateApprovalText(text), text);
    });
  }

  it("includes the ellipsis in the 256-unit approval text budget", () => {
    assert.equal(truncateApprovalText("a".repeat(257)), "a".repeat(255) + "…");
  });

  for (const maxLength of [48, 64, 241]) {
    it(`supports the internal ${maxLength}-unit approval text budget`, () => {
      assert.equal(
        truncateApprovalText("a".repeat(maxLength + 1), maxLength),
        "a".repeat(maxLength - 1) + "…",
      );
    });
  }

  it("does not split an emoji at the approval text boundary", () => {
    assert.equal(
      truncateApprovalText("a".repeat(254) + "😀z"),
      "a".repeat(254) + "…",
    );
    assert.equal(
      truncateApprovalText("a".repeat(253) + "😀zz"),
      "a".repeat(253) + "😀…",
    );
  });

  it("counts CJK approval text using the same UTF-16 budget", () => {
    assert.equal(truncateApprovalText("险".repeat(257)), "险".repeat(255) + "…");
  });

  it("buildTraceContext accepts snake_case and camelCase with snake_case precedence", () => {
    const context = buildTraceContext(
      {
        sessionId: "camel-session",
        session_id: "snake-session",
        runId: "camel-run",
        run_id: "snake-run",
        traceId: "trace-1",
        agentName: "spoofed",
      },
      {},
    );

    assert.deepEqual(context, {
      agent_name: "openclaw",
      trace_id: "trace-1",
      session_id: "snake-session",
      run_id: "snake-run",
    });
  });

  it("buildTraceContext searches direct event before direct ctx and ignores nested trace objects", () => {
    const context = buildTraceContext(
      {
        sessionId: "event-session",
        runId: "event-run",
        toolCallId: "event-tool",
        trace: {
          traceId: "nested-event-trace",
          sessionId: "nested-event-session",
          runId: "nested-event-run",
          callId: "nested-event-call",
          toolUseId: "nested-event-tool",
        },
      },
      {
        trace_id: "direct-ctx-trace",
        session_id: "direct-ctx-session",
        run_id: "direct-ctx-run",
        trace: {
          run_id: "nested-ctx-run",
          call_id: "nested-ctx-call",
          tool_call_id: "nested-ctx-tool",
        },
      },
    );

    assert.deepEqual(context, {
      agent_name: "openclaw",
      trace_id: "direct-ctx-trace",
      session_id: "event-session",
      run_id: "event-run",
      tool_call_id: "event-tool",
    });
  });

  it("buildTraceContext ignores nested trace-only input except fixed agent name", () => {
    const context = buildTraceContext(
      {
        trace: {
          sessionId: "nested-session",
          runId: "nested-run",
          toolCallId: "nested-tool",
        },
      },
      {},
    );

    assert.deepEqual(context, { agent_name: "openclaw" });
  });

  it("buildTraceContext ignores empty and non-string values except fixed agent name", () => {
    const context = buildTraceContext(
      {
        trace_id: "",
        session_id: 123,
        run_id: "  ",
        call_id: null,
      },
      {},
    );

    assert.deepEqual(context, { agent_name: "openclaw" });
  });

  it("buildTraceContext always returns fixed OpenClaw agent name", () => {
    const context = buildTraceContext(
      { agent_name: "hermes", agentName: "cosh" },
      { agent_name: "spoofed" },
    );

    assert.deepEqual(context, { agent_name: "openclaw" });
  });

  it("callAgentSecCli injects trace context before the subcommand for mocks", async () => {
    let capturedArgs: string[] | undefined;
    _setCliMock(async (args) => {
      capturedArgs = args;
      return { stdout: "{}", stderr: "", exitCode: 0 };
    });

    await callAgentSecCli(["scan-code", "--code", "echo ok"], {
      traceContext: { session_id: "session-1", run_id: "run-1" },
    });

    assert.deepEqual(capturedArgs?.slice(0, 2), [
      "--trace-context",
      JSON.stringify({ session_id: "session-1", run_id: "run-1" }),
    ]);
    assert.equal(capturedArgs?.[2], "scan-code");
  });

  it("callAgentSecCli injects trace context before the subcommand for execFile", async () => {
    const tempDir = mkdtempSync(resolve(tmpdir(), "openclaw-utils-"));
    tempDirs.push(tempDir);
    const capturePath = resolve(tempDir, "args.json");
    const cliPath = resolve(tempDir, "agent-sec-cli");
    writeFileSync(
      cliPath,
      [
        `#!${process.execPath}`,
        "const fs = require('node:fs');",
        "fs.writeFileSync(process.env.AGENT_SEC_ARG_CAPTURE_PATH, JSON.stringify(process.argv.slice(2)));",
        "process.stdout.write('{}');",
      ].join("\n"),
    );
    chmodSync(cliPath, 0o755);
    process.env.PATH = tempDir;
    process.env.AGENT_SEC_ARG_CAPTURE_PATH = capturePath;

    const result = await callAgentSecCli(["scan-code", "--code", "echo ok"], {
      traceContext: { trace_id: "trace-1", tool_call_id: "tool-1" },
    });

    assert.equal(result.exitCode, 0);
    const capturedArgs = JSON.parse(readFileSync(capturePath, "utf8"));
    assert.deepEqual(capturedArgs.slice(0, 2), [
      "--trace-context",
      JSON.stringify({ trace_id: "trace-1", tool_call_id: "tool-1" }),
    ]);
    assert.equal(capturedArgs[2], "scan-code");
  });

  it("preserves spawn error details when agent-sec-cli cannot be started", async () => {
    process.env.PATH = "";

    const result = await callAgentSecCli(["observability", "record"], {
      timeout: 100,
    });

    assert.equal(result.exitCode, 1);
    assert.match(result.stderr, /agent-sec-cli/);
    assert.match(result.stderr, /ENOENT/);
  });

  it("bounds truncateApprovalText safely when maxLength is zero, negative, NaN, or one", () => {
    assert.equal(truncateApprovalText("abcdef", 0), "");
    assert.equal(truncateApprovalText("abcdef", -10), "");
    assert.equal(truncateApprovalText("abcdef", Number.NaN), "");
    assert.equal(truncateApprovalText("abcdef", 1), "…");
    assert.equal(truncateApprovalText("a", 1), "a");
    assert.equal(truncateApprovalText("", 0), "");
  });

  it("does not misreport maxBuffer overflow as a timeout exit code 124", async () => {
    const tempDir = mkdtempSync(resolve(tmpdir(), "openclaw-maxbuf-"));
    tempDirs.push(tempDir);
    const cliPath = resolve(tempDir, "agent-sec-cli");
    writeFileSync(
      cliPath,
      `#!${process.execPath}\nprocess.stdout.write("x".repeat(1_200_000));\n`,
    );
    chmodSync(cliPath, 0o755);
    process.env.PATH = tempDir;

    const result = await callAgentSecCli(["scan-code", "--code", "echo big"], {
      timeout: 5_000,
    });

    assert.notEqual(result.exitCode, 124);
    assert.equal(result.exitCode, 1);
    assert.match(result.stderr, /stdout maxBuffer/i);
    assert.doesNotMatch(result.stderr, /timed out/i);
  });

  it("classifies execFile maxBuffer error with killed=true as exitCode 1 instead of 124", async () => {
    _setExecFileMock((_file, _args, _options, callback) => {
      const err = Object.assign(new Error("stdout maxBuffer length exceeded"), {
        cmd: "agent-sec-cli",
        killed: true,
        code: "ERR_CHILD_PROCESS_STDIO_MAXBUFFER",
      });
      callback(err, "", "");
      return { stdin: null };
    });

    const maxBufResult = await callAgentSecCli(["scan-code", "--code", "echo big"], {
      timeout: 5_000,
    });

    assert.equal(maxBufResult.exitCode, 1);
    assert.match(maxBufResult.stderr, /stdout maxBuffer/i);
    assert.doesNotMatch(maxBufResult.stderr, /timed out/i);

    _setExecFileMock((_file, _args, _options, callback) => {
      const err = Object.assign(new Error("Command failed"), {
        cmd: "agent-sec-cli",
        killed: true,
      });
      callback(err, "", "");
      return { stdin: null };
    });

    const timeoutResult = await callAgentSecCli(["scan-code", "--code", "sleep 10"], {
      timeout: 5_000,
    });

    assert.equal(timeoutResult.exitCode, 124);
    assert.match(timeoutResult.stderr, /timed out/i);
  });

  it("handles circular references, BigInt, Error, and __proto__ in recordOpenClawObservability", async () => {
    const seenScans: string[] = [];
    let recordedStdin = "";
    _setCliMock(async (args, opts) => {
      if (args[0] === "scan-pii") {
        const text = opts.stdin ?? "";
        seenScans.push(text);
        return {
          exitCode: 0,
          stdout: JSON.stringify({ redacted_text: text.replace(/sk-secret-123/g, "[REDACTED]") }),
          stderr: "",
        };
      }
      recordedStdin = opts.stdin ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    const shared = { tag: "shared" };
    const cyclicObj: Record<string, unknown> = { label: "loop", sharedA: shared, sharedB: shared };
    cyclicObj.self = cyclicObj;
    const cyclicArr: unknown[] = ["first"];
    cyclicArr.push(cyclicArr);
    const protoMetrics = JSON.parse('{"__proto__":{"polluted":true},"keep":"ok"}');

    const res = await recordOpenClawObservability({
      hook: "after_tool_call",
      observedAt: "2026-12-18T00:00:00Z",
      metadata: { sessionId: "s-1", runId: "r-1", toolCallId: "t-1" },
      metrics: {
        seq: 9007199254740993n,
        cyclicObj,
        cyclicArr,
        protoMetrics,
        error: new Error("failed with sk-secret-123"),
        parameters: { token: "sk-secret-123", count: 42n },
      },
    });

    assert.equal(res.exitCode, 0);
    assert.equal(({} as Record<string, unknown>).polluted, undefined);
    const payload = JSON.parse(recordedStdin);
    assert.equal(payload.metrics.seq, "9007199254740993");
    assert.equal(payload.metrics.cyclicObj.self, "[Circular]");
    assert.deepEqual(payload.metrics.cyclicObj.sharedA, { tag: "shared" });
    assert.deepEqual(payload.metrics.cyclicObj.sharedB, { tag: "shared" });
    assert.equal(payload.metrics.cyclicArr[1], "[Circular]");
    assert.equal(payload.metrics.error.name, "Error");
    assert.equal(payload.metrics.error.message, "failed with [REDACTED]");
    assert.equal(typeof payload.metrics.error.stack, "string");
    assert.deepEqual(payload.metrics.parameters, { token: "[REDACTED]", count: "42" });
    assert.equal(Object.prototype.hasOwnProperty.call(payload.metrics.protoMetrics, "__proto__"), true);
    assert.ok(seenScans.some((s) => s.includes("failed with sk-secret-123")));
    assert.ok(seenScans.some((s) => s.includes('"count":"42"')));
  });

  it("preserves scalar Error code, errno, and syscall through the observability redaction path", async () => {
    const seenScans: string[] = [];
    let recordedStdin = "";
    _setCliMock(async (args, opts) => {
      if (args[0] === "scan-pii") {
        const text = opts.stdin ?? "";
        seenScans.push(text);
        return {
          exitCode: 0,
          stdout: JSON.stringify({ redacted_text: text.replace(/sk-secret-123/g, "[REDACTED]") }),
          stderr: "",
        };
      }
      recordedStdin = opts.stdin ?? "";
      return { exitCode: 0, stdout: "", stderr: "" };
    });

    const tempDir = mkdtempSync(resolve(tmpdir(), "openclaw-enoent-"));
    tempDirs.push(tempDir);
    let enoentError: NodeJS.ErrnoException | undefined;
    try {
      readFileSync(resolve(tempDir, "missing-sk-secret-123.txt"), "utf8");
    } catch (err) {
      enoentError = err as NodeJS.ErrnoException;
    }
    assert.ok(enoentError instanceof Error);
    assert.equal(enoentError.code, "ENOENT");

    const customError = Object.assign(new Error("custom failure"), {
      code: "ERR_sk-secret-123",
      errno: -13,
      syscall: "open_sk-secret-123",
    });

    const res = await recordOpenClawObservability({
      hook: "after_tool_call",
      observedAt: "2026-12-18T00:00:00Z",
      metadata: { sessionId: "s-1", runId: "r-1", toolCallId: "t-1" },
      metrics: {
        result: { details: { cause: enoentError } },
        error: customError,
      },
    });

    assert.equal(res.exitCode, 0);
    const payload = JSON.parse(recordedStdin);
    const cause = payload.metrics.result.details.cause;
    assert.equal(cause.name, "Error");
    assert.equal(cause.code, "ENOENT");
    assert.equal(cause.errno, enoentError.errno);
    assert.equal(typeof cause.errno, "number");
    assert.equal(cause.syscall, enoentError.syscall);
    assert.equal(typeof cause.syscall, "string");
    assert.doesNotMatch(cause.message, /sk-secret-123/);
    assert.match(cause.message, /\[REDACTED\]/);
    assert.ok(seenScans.some((s) => s.includes('"code":"ENOENT"') && s.includes("sk-secret-123")));

    assert.equal(payload.metrics.error.code, "ERR_[REDACTED]");
    assert.equal(payload.metrics.error.errno, -13);
    assert.equal(payload.metrics.error.syscall, "open_[REDACTED]");
  });

  it("returns exitCode 1 instead of rejecting when top-level observability payload throws on JSON serialization", async () => {
    _setCliMock(async () => ({ exitCode: 0, stdout: "", stderr: "" }));
    const throwingMetadata = {
      toJSON() {
        throw new Error("cannot serialize metadata");
      },
    };
    const res = await recordOpenClawObservability({
      hook: "llm_input",
      observedAt: "2026-12-18T00:00:00Z",
      metadata: throwingMetadata,
      metrics: { model_id: "test-model" },
    });

    assert.equal(res.exitCode, 1);
    assert.match(res.stderr, /failed to serialize observability payload/);
  });

  it("preserves __proto__ as an own property in compactRecord without mutating prototype", () => {
    const input = JSON.parse('{"__proto__":{"polluted":true},"a":1}') as Record<string, unknown>;
    input.b = undefined;
    const compacted = compactRecord(input);

    assert.equal(Object.getPrototypeOf(compacted), Object.prototype);
    assert.equal(Object.prototype.hasOwnProperty.call(compacted, "__proto__"), true);
    assert.deepEqual(Object.getOwnPropertyDescriptor(compacted, "__proto__")?.value, { polluted: true });
    assert.equal(compacted.a, 1);
    assert.equal("b" in compacted, false);
  });
});
