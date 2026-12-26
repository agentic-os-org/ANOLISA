import { execFile, type ChildProcess, type ExecFileException } from "node:child_process";

export type HookPolicy = "observe" | "warn" | "ask" | "block";

const HOOK_POLICIES = new Set<HookPolicy>(["observe", "warn", "ask", "block"]);
const HOOK_POLICY_ALIASES: Record<string, HookPolicy> = {
  debug: "observe",
  deny: "block",
};

/** Keep approval text within its UTF-16 budget without splitting a surrogate pair. */
export function truncateApprovalText(text: string, maxLength = 256): string {
  if (!Number.isFinite(maxLength) || maxLength <= 0) return "";
  if (text.length <= maxLength) return text;
  if (maxLength === 1) return "…";
  let end = maxLength - 1;
  const lastUnit = text.charCodeAt(end - 1);
  if (lastUnit >= 0xd800 && lastUnit <= 0xdbff) end -= 1;
  return text.slice(0, end) + "…";
}

export function envFlagEnabled(name: string, defaultValue = true): boolean {
  const value = process.env[name];
  if (value === undefined) {
    return defaultValue;
  }
  const normalized = value.trim().toLowerCase();
  if (normalized === "true") {
    return true;
  }
  if (normalized === "false") {
    return false;
  }
  return defaultValue;
}

export function normalizeHookPolicy(value: unknown, defaultValue: HookPolicy): HookPolicy {
  if (typeof value !== "string") return defaultValue;
  const normalized = value.trim().toLowerCase();
  const policy = HOOK_POLICY_ALIASES[normalized] ?? normalized;
  return HOOK_POLICIES.has(policy as HookPolicy) ? (policy as HookPolicy) : defaultValue;
}

export function isHookPolicyValue(value: unknown): boolean {
  if (typeof value !== "string") return false;
  const normalized = value.trim().toLowerCase();
  return normalized in HOOK_POLICY_ALIASES || HOOK_POLICIES.has(normalized as HookPolicy);
}

export function envHookPolicy(name: string, defaultValue: HookPolicy): HookPolicy {
  return normalizeHookPolicy(process.env[name], defaultValue);
}

/**
 * True when the host runtime exposes the model-entry gate (`before_agent_run`).
 * Stable OpenClaw >=2026.5.12 moved inbound text there; prereleases and
 * unrecognized builds keep the legacy `before_dispatch` inbound event.
 *
 * Suffix semantics: `+<...>` is semver build metadata (stable); `-<digits>`
 * is a package revision of a stable release (e.g. 2026.7.1-2, the deployed
 * packaging scheme); any other `-` suffix marks a prerelease, which stays on
 * the legacy path — misclassifying a prerelease as stable would register a
 * hook the host never fires.
 */
export function supportsModelInputGate(version: unknown): boolean {
  if (typeof version !== "string") return false;
  const match = /^(\d+)\.(\d+)\.(\d+)(?:\+[0-9A-Za-z.-]+|-\d+)?$/.exec(version);
  if (!match) return false;
  const [year, month, day] = match.slice(1, 4).map(Number);
  return (
    year > 2026 || (year === 2026 && (month > 5 || (month === 5 && day >= 12)))
  );
}

export type CliResult = {
  /** Raw stdout text (may be empty) */
  stdout: string;
  /** Raw stderr text (may be empty) */
  stderr: string;
  /** Process exit code (0 = success) */
  exitCode: number;
};

export type CliCallOptions = {
  timeout?: number;
  stdin?: string;
  traceContext?: TraceContext;
};

export type TraceContext = {
  agent_name?: string;
  trace_id?: string;
  session_id?: string;
  run_id?: string;
  call_id?: string;
  tool_call_id?: string;
};

type UnknownRecord = Record<string, unknown>;

type TraceFieldSpec = {
  outputKey: keyof TraceContext;
  inputKeys: string[];
};

const TRACE_FIELD_SPECS: TraceFieldSpec[] = [
  { outputKey: "trace_id", inputKeys: ["trace_id", "traceId"] },
  { outputKey: "session_id", inputKeys: ["session_id", "sessionId"] },
  { outputKey: "run_id", inputKeys: ["run_id", "runId"] },
  { outputKey: "call_id", inputKeys: ["call_id", "callId"] },
  {
    outputKey: "tool_call_id",
    inputKeys: ["tool_call_id", "toolCallId", "tool_use_id", "toolUseId"],
  },
];

function asRecord(value: unknown): UnknownRecord | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return undefined;
  }
  return value as UnknownRecord;
}

function traceValue(record: UnknownRecord | undefined, keys: string[]): string | undefined {
  if (!record) {
    return undefined;
  }

  for (const key of keys) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
  }
  return undefined;
}

export function buildTraceContext(event: unknown, ctx: unknown): TraceContext {
  const eventRecord = asRecord(event);
  const ctxRecord = asRecord(ctx);
  const sources = [eventRecord, ctxRecord];
  const traceContext: TraceContext = { agent_name: "openclaw" };

  for (const spec of TRACE_FIELD_SPECS) {
    for (const source of sources) {
      const value = traceValue(source, spec.inputKeys);
      if (value !== undefined) {
        traceContext[spec.outputKey] = value;
        break;
      }
    }
  }

  return traceContext;
}

// ---------------------------------------------------------------------------
// Test-only mock support
// ---------------------------------------------------------------------------
type CliMockFn = (args: string[], opts: CliCallOptions) => Promise<CliResult>;
type ExecFileCallback = (
  error: ExecFileException | null,
  stdout: string,
  stderr: string,
) => void;
type ExecFileRunner = (
  file: string,
  args: readonly string[],
  options: { timeout: number; maxBuffer: number; encoding: "utf8" },
  callback: ExecFileCallback,
) => Pick<ChildProcess, "stdin">;

let _mockFn: CliMockFn | undefined;
let _execFileFn: ExecFileRunner = execFile;

/** Test-only: override callAgentSecCli with a mock function. */
export function _setCliMock(fn: CliMockFn): void {
  _mockFn = fn;
}

/** Test-only: override child_process.execFile used by callAgentSecCli. */
export function _setExecFileMock(fn: ExecFileRunner): void {
  _execFileFn = fn;
}

/** Test-only: remove mock and restore real CLI execution. */
export function _resetCliMock(): void {
  _mockFn = undefined;
  _execFileFn = execFile;
}

/**
 * Execute an agent-sec-cli subcommand and return the raw output.
 * Each capability is responsible for parsing stdout on its own.
 */
export async function callAgentSecCli(
  args: string[],
  opts: CliCallOptions = {},
): Promise<CliResult> {
  const finalArgs =
    opts.traceContext && Object.keys(opts.traceContext).length > 0
      ? ["--trace-context", JSON.stringify(opts.traceContext), ...args]
      : args;

  // If a mock is active, delegate to it instead of spawning a real process.
  if (_mockFn) {
    return _mockFn(finalArgs, opts);
  }

  const timeout = opts.timeout ?? 5000;

  return new Promise((resolve) => {
    const child = _execFileFn(
      "agent-sec-cli",
      finalArgs,
      { timeout, maxBuffer: 1024 * 1024, encoding: "utf8" },
      (error, stdout, stderr) => {
        // Fail-open: Never reject. Always resolve with error status.
        // Capabilities check exitCode !== 0 to handle CLI failures gracefully.

        // Timeout: execFile sets error.killed = true (or ETIMEDOUT), whereas
        // maxBuffer overflow also kills the child with ERR_CHILD_PROCESS_STDIO_MAXBUFFER.
        const errorCode = (error as NodeJS.ErrnoException | null)?.code;
        const isMaxBufferError = errorCode === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER";
        if (error && !isMaxBufferError && (error.killed || errorCode === "ETIMEDOUT")) {
          resolve({
            stdout: "",
            stderr: `agent-sec-cli timed out after ${timeout}ms`,
            exitCode: 124, // Standard timeout exit code
          });
          return;
        }

        // Return raw output — let each capability decide what to do
        resolve({
          stdout: stdout.trim(),
          stderr: stderr.trim() || error?.message || "",
          exitCode: typeof error?.code === "number" ? error.code : (error ? 1 : 0),
        });
      },
    );

    if (opts.stdin !== undefined) {
      child.stdin?.on("error", () => {
        // The CLI may fail before reading stdin; fail-open via the process callback.
      });
      try {
        child.stdin?.end(opts.stdin);
      } catch {
        // stdin write failures are reported through the process callback.
      }
    }
  });
}

export type OpenClawObservabilityRecord = Record<string, unknown>;

const OBSERVABILITY_SENSITIVE_KEYS = new Set([
  "prompt",
  "user_input",
  "system_prompt",
  "messages",
  "response",
  "parameters",
  "result",
  "error",
  "tool_calls",
]);
const DROP = Symbol("drop-sensitive-observability-field");
const DEFAULT_OBSERVABILITY_TIMEOUT_SECONDS = 5;
const MAX_OBSERVABILITY_TIMEOUT_SECONDS = 5;

function observabilityTimeoutMs(): number {
  const rawTimeout = process.env.OBSERVABILITY_TIMEOUT;
  if (rawTimeout === undefined) {
    return DEFAULT_OBSERVABILITY_TIMEOUT_SECONDS * 1000;
  }
  const seconds = Number(rawTimeout);
  if (!Number.isSafeInteger(seconds) || seconds <= 0) {
    return DEFAULT_OBSERVABILITY_TIMEOUT_SECONDS * 1000;
  }
  return Math.min(seconds, MAX_OBSERVABILITY_TIMEOUT_SECONDS) * 1000;
}

type RedactionCache = Map<string, Promise<string | undefined>>;

function redactTextForObservability(
  text: string,
  timeout: number,
  cache: RedactionCache,
): Promise<string | undefined> {
  const cached = cache.get(text);
  if (cached !== undefined) {
    return cached;
  }

  const pending = (async () => {
    const result = await callAgentSecCli(
      [
        "scan-pii",
        "--stdin",
        "--format",
        "json",
        "--redact-output",
        "--source",
        "observability",
      ],
      { stdin: text, timeout },
    );
    if (result.exitCode !== 0) {
      return undefined;
    }
    try {
      const data: unknown = JSON.parse(result.stdout);
      if (data && typeof data === "object" && !Array.isArray(data)) {
        const redactedText = (data as { redacted_text?: unknown }).redacted_text;
        return typeof redactedText === "string" ? redactedText : undefined;
      }
      return undefined;
    } catch {
      return undefined;
    }
  })();

  cache.set(text, pending);
  return pending;
}

function assignSafeProperty(
  target: Record<string, unknown>,
  key: string,
  value: unknown,
): void {
  if (key === "__proto__") {
    Object.defineProperty(target, key, {
      value,
      enumerable: true,
      configurable: true,
      writable: true,
    });
  } else {
    target[key] = value;
  }
}

const ERROR_DIAGNOSTIC_KEYS = ["code", "errno", "syscall"] as const;

function normalizeJsonLeaf(value: unknown): unknown {
  if (typeof value === "bigint") {
    return value.toString();
  }
  if (value instanceof Error) {
    const normalized: Record<string, unknown> = {
      name: value.name || "Error",
      message: value.message,
    };
    if (typeof value.stack === "string") {
      normalized.stack = value.stack;
    }
    const details = value as unknown as Record<string, unknown>;
    for (const key of ERROR_DIAGNOSTIC_KEYS) {
      const field = details[key];
      if (typeof field === "string" || (typeof field === "number" && Number.isFinite(field))) {
        normalized[key] = field;
      }
    }
    return normalized;
  }
  return value;
}

function sanitizeForJson(value: unknown, ancestors: WeakSet<object>): unknown {
  const leaf = normalizeJsonLeaf(value);
  if (leaf !== value) {
    return leaf;
  }
  if (value && typeof value === "object") {
    if (ancestors.has(value)) {
      return "[Circular]";
    }
    ancestors.add(value);
    try {
      if (Array.isArray(value)) {
        return value.map((item) => sanitizeForJson(item, ancestors));
      }
      const normalized: Record<string, unknown> = {};
      for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
        assignSafeProperty(normalized, key, sanitizeForJson(item, ancestors));
      }
      return normalized;
    } finally {
      ancestors.delete(value);
    }
  }
  return value;
}

function stringifySensitiveValue(value: unknown): string | undefined {
  try {
    return JSON.stringify(value, (_key, item) => normalizeJsonLeaf(item));
  } catch {
    return undefined;
  }
}

function safeJsonStringify(value: unknown): string | undefined {
  try {
    return JSON.stringify(sanitizeForJson(value, new WeakSet()));
  } catch {
    return undefined;
  }
}

async function redactSensitiveValue(
  value: unknown,
  timeout: number,
  cache: RedactionCache,
): Promise<unknown | typeof DROP> {
  if (value === null) {
    return null;
  }
  if (value === undefined) {
    return DROP;
  }
  if (typeof value === "string") {
    const redacted = await redactTextForObservability(value, timeout, cache);
    return redacted === undefined ? DROP : redacted;
  }

  const encoded = stringifySensitiveValue(value);
  let serialized: string;
  if (typeof encoded === "string") {
    serialized = encoded;
  } else {
    try {
      serialized = String(value);
    } catch {
      return DROP;
    }
  }
  const redacted = await redactTextForObservability(serialized, timeout, cache);
  if (redacted === undefined) {
    return DROP;
  }
  try {
    return JSON.parse(redacted);
  } catch {
    return redacted;
  }
}

async function redactObservabilityValue(
  value: unknown,
  timeout: number,
  cache: RedactionCache,
  ancestors: ReadonlySet<object> = new Set(),
): Promise<unknown | typeof DROP> {
  const leaf = normalizeJsonLeaf(value);
  if (leaf !== value) {
    return leaf;
  }
  if (Array.isArray(value)) {
    if (ancestors.has(value)) {
      return "[Circular]";
    }
    const nextAncestors = new Set(ancestors);
    nextAncestors.add(value);
    const redactedItems = await Promise.all(
      value.map((item) => redactObservabilityValue(item, timeout, cache, nextAncestors)),
    );
    return redactedItems.filter((item) => item !== DROP);
  }
  if (value && typeof value === "object") {
    if (ancestors.has(value)) {
      return "[Circular]";
    }
    const nextAncestors = new Set(ancestors);
    nextAncestors.add(value);
    const entries = await Promise.all(
      Object.entries(value as Record<string, unknown>).map(async ([key, item]) => {
        const safeItem = OBSERVABILITY_SENSITIVE_KEYS.has(key)
          ? await redactSensitiveValue(item, timeout, cache)
          : await redactObservabilityValue(item, timeout, cache, nextAncestors);
        return [key, safeItem] as const;
      }),
    );
    const redacted: Record<string, unknown> = {};
    for (const [key, item] of entries) {
      if (item !== DROP) {
        assignSafeProperty(redacted, key, item);
      }
    }
    return redacted;
  }
  return value;
}

async function redactObservabilityRecord(
  event: OpenClawObservabilityRecord,
  timeout: number,
): Promise<OpenClawObservabilityRecord> {
  const metrics = event.metrics;
  if (!metrics || typeof metrics !== "object" || Array.isArray(metrics)) {
    return event;
  }
  const cache: RedactionCache = new Map();
  const safeMetrics = await redactObservabilityValue(metrics, timeout, cache);
  return {
    ...event,
    metrics:
      safeMetrics && typeof safeMetrics === "object" && !Array.isArray(safeMetrics)
        ? (safeMetrics as Record<string, unknown>)
        : {},
  };
}

/**
 * Emit one OpenClaw observability record to agent-sec-cli via stdin.
 * Logging is best-effort: callers must not use failures to alter OpenClaw behavior.
 */
export async function recordOpenClawObservability(
  event: OpenClawObservabilityRecord,
): Promise<CliResult> {
  const timeout = observabilityTimeoutMs();
  const safeEvent = await redactObservabilityRecord(event, timeout);
  const serialized = safeJsonStringify(safeEvent);
  if (serialized === undefined) {
    return {
      stdout: "",
      stderr: "failed to serialize observability payload",
      exitCode: 1,
    };
  }
  return callAgentSecCli(
    ["observability", "record", "--format", "json", "--stdin"],
    {
      stdin: serialized,
      timeout,
    },
  );
}
