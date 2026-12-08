import { describe, it, afterEach } from "node:test";
import assert from "node:assert/strict";
import {
  afterToolCallPiiScanText,
  modelInputPiiScanText,
  piiScanInputSha256,
  valueToText,
} from "../../src/helpers/pii-text.js";
import { buildOpenClawObservabilityRecord } from "../../src/helpers/observability/record.js";
import { piiScan } from "../../src/capabilities/pii-scan.js";
import { _resetCliMock, _setCliMock } from "../../src/utils.js";

function createCircularNullProto(): Record<string, unknown> {
  const obj = Object.create(null) as Record<string, unknown>;
  obj.self = obj;
  return obj;
}

describe("pii-text helpers", () => {
  afterEach(() => {
    _resetCliMock();
  });

  it("valueToText always returns a string for values where JSON.stringify returns undefined", () => {
    assert.equal(valueToText(Symbol("tok")), "Symbol(tok)");
    const fn = () => "secret";
    assert.equal(valueToText(fn), String(fn));
    assert.equal(
      valueToText({
        toJSON() {
          return undefined;
        },
      }),
      "[object Object]",
    );
  });

  it("valueToText safely handles BigInt, circular, and unstringifiable values", () => {
    assert.equal(valueToText(42n), "42");

    const circular: Record<string, unknown> = {};
    circular.self = circular;
    assert.equal(valueToText(circular), "[object Object]");

    assert.equal(valueToText(createCircularNullProto()), "");

    const nullProtoUndefJson = Object.create(null) as Record<string, unknown>;
    nullProtoUndefJson.toJSON = () => undefined;
    assert.equal(valueToText(nullProtoUndefJson), "");

    const throwingBoth = {
      toJSON() {
        throw new Error("toJSON failed");
      },
      toString() {
        throw new Error("toString failed");
      },
    };
    assert.equal(valueToText(throwingBoth), "");
  });

  it("afterToolCallPiiScanText falls back to error when result cannot be stringified", () => {
    assert.equal(
      afterToolCallPiiScanText({
        result: createCircularNullProto(),
        error: "password=secret",
      }),
      "password=secret",
    );
    assert.equal(
      afterToolCallPiiScanText({
        result: {
          toJSON() {
            return undefined;
          },
          toString() {
            return "   ";
          },
        },
        error: "token=abc",
      }),
      "token=abc",
    );
    assert.equal(
      afterToolCallPiiScanText({
        result: Symbol("tool-output"),
        error: "fallback-ignored",
      }),
      "Symbol(tool-output)",
    );
  });

  it("modelInputPiiScanText preserves prompt and text blocks alongside non-JSON toolCall arguments", () => {
    const text = modelInputPiiScanText({
      systemPrompt: "sys",
      prompt: "user prompt",
      messages: [
        {
          role: "assistant",
          content: [
            { type: "toolCall", arguments: Symbol("arg") },
            { type: "toolCall", arguments: createCircularNullProto() },
            { type: "text", text: "assistant text" },
          ],
        },
      ],
    });
    assert.equal(text, "sys\n\nuser prompt\n\nSymbol(arg)\n\nassistant text");
  });

  it("buildOpenClawObservabilityRecord preserves after_tool_call metrics for non-JSON and unstringifiable results", () => {
    const symbolRecord = buildOpenClawObservabilityRecord(
      "after_tool_call",
      {
        runId: "run-1",
        sessionId: "session-1",
        toolCallId: "tool-1",
        durationMs: 15,
        result: Symbol("sym-res"),
      },
      {},
    );
    assert.ok(symbolRecord);
    assert.equal(symbolRecord.metrics.duration_ms, 15);
    assert.equal(
      symbolRecord.metrics.pii_scan_input_sha256,
      piiScanInputSha256("Symbol(sym-res)"),
    );

    const errorFallbackRecord = buildOpenClawObservabilityRecord(
      "after_tool_call",
      {
        runId: "run-2",
        sessionId: "session-2",
        toolCallId: "tool-2",
        durationMs: 25,
        result: createCircularNullProto(),
        error: "password=secret",
      },
      {},
    );
    assert.ok(errorFallbackRecord);
    assert.equal(errorFallbackRecord.metrics.duration_ms, 25);
    assert.equal(errorFallbackRecord.metrics.error, "password=secret");
    assert.equal(
      errorFallbackRecord.metrics.pii_scan_input_sha256,
      piiScanInputSha256("password=secret"),
    );
  });

  it("piiScan scans coerced before_tool_call params and error fallback in after_tool_call instead of failing open", async () => {
    const scannedInputs: string[] = [];
    const logs: string[] = [];
    const hooks: Array<{ hookName: string; handler: (event: any, ctx?: any) => Promise<any> }> = [];
    _setCliMock(async (_args, opts) => {
      scannedInputs.push(opts.stdin ?? "");
      return {
        exitCode: 0,
        stdout: JSON.stringify({
          verdict: "deny",
          findings: [{ type: "credential", severity: "deny" }],
        }),
        stderr: "",
      };
    });

    piiScan.register({
      pluginConfig: { capabilities: { "pii-scan-user-input": { policy: "block" } } },
      runtime: { version: "2026.9.2" },
      logger: {
        info: (msg: string) => logs.push(`[INFO] ${msg}`),
        warn: (msg: string) => logs.push(`[WARN] ${msg}`),
        error: (msg: string) => logs.push(`[ERROR] ${msg}`),
        debug: (msg: string) => logs.push(`[DEBUG] ${msg}`),
      },
      on: (hookName: string, handler: any) => {
        hooks.push({ hookName, handler });
      },
    } as any);

    const beforeToolCall = hooks.find((hook) => hook.hookName === "before_tool_call");
    const afterToolCall = hooks.find((hook) => hook.hookName === "after_tool_call");
    assert.ok(beforeToolCall);
    assert.ok(afterToolCall);

    const beforeResult = await beforeToolCall.handler(
      { toolName: "exec", params: Symbol("password=secret") },
      {},
    );
    assert.equal(beforeResult?.block, true);
    assert.equal(scannedInputs[0], "Symbol(password=secret)");

    await afterToolCall.handler(
      {
        toolName: "exec",
        result: createCircularNullProto(),
        error: "password=secret",
      },
      {},
    );
    assert.equal(scannedInputs[1], "password=secret");
    assert.ok(!logs.some((log) => log.includes("failed open")));
  });
});
