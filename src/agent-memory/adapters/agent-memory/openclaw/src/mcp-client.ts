/**
 * MCP stdio client for agent-memory.
 *
 * Spawns the agent-memory binary as a child process, communicates via
 * JSON-RPC 2.0 over stdin/stdout pipes. Implements lazy start (first
 * tool call triggers spawn), single-instance reuse, and automatic
 * respawn on child process crash (bounded by MAX_RESPAWN_ATTEMPTS).
 */

import { ChildProcess, spawn } from "node:child_process";
import { once } from "node:events";
import type { AgentMemoryConfig } from "./config.js";

// Build-time injection by esbuild's --define flag (see package.json
// "build" script). Falls back to "0.0.0-dev" when the bundle is loaded
// outside the Makefile pipeline (e.g. `tsx tests/...`). The Makefile
// `sync-versions` target writes Cargo.toml's version into package.json
// just before npm runs, so the bundle always ships in lock-step with
// the Rust crate — no second source of truth.
declare const __AGENT_MEMORY_VERSION__: string | undefined;
const PLUGIN_VERSION: string =
  typeof __AGENT_MEMORY_VERSION__ === "string" ? __AGENT_MEMORY_VERSION__ : "0.0.0-dev";

type JsonRpcRequest = {
  jsonrpc: "2.0";
  id: number;
  method: string;
  params?: Record<string, unknown>;
};

type JsonRpcResponse = {
  jsonrpc: "2.0";
  id: number;
  result?: unknown;
  error?: {
    code: number;
    message: string;
    data?: unknown;
  };
};

type PendingCall = {
  resolve: (value: unknown) => void;
  reject: (reason: Error) => void;
  timeout: NodeJS.Timeout;
};

const INIT_TIMEOUT_MS = 10_000;
// Per-method timeouts. The defaults are conservative; agent-memory
// tools that walk the mount tree (mem_grep, memory_get_context,
// memory_search after a fresh `cargo vendor`) can take seconds on a
// large store. The plugin config doesn't expose this yet, but the
// table is the single place to tune it.
const DEFAULT_CALL_TIMEOUT_MS = 30_000;
const TOOL_TIMEOUT_MS: Record<string, number> = {
  mem_grep: 120_000,
  memory_search: 120_000,
  memory_get_context: 120_000,
  mem_snapshot: 120_000,
  mem_snapshot_restore: 300_000,
};
const MAX_RESPAWN_ATTEMPTS = 3;

// Allowlist of env vars passed to the agent-memory subprocess. Avoid
// leaking the parent's full environment (which on a desktop dev box
// may include unrelated secrets) into the child process.
//
// USER_ID is an exact-match entry, NOT a prefix: a prefix match would
// accidentally let unrelated vars like USER_IDX through.
const ENV_ALLOWLIST = new Set([
  "PATH",
  "HOME",
  "USER",
  "USER_ID",
  "LANG",
  "LC_ALL",
  "LC_CTYPE",
  "TZ",
  "TMPDIR",
  "XDG_RUNTIME_DIR",
]);
// Prefixes end with `_` so partial-name collisions (USER_ID vs USER_IDX,
// MEMORY_FOO vs MEMORYCACHE) cannot leak through.
const ENV_PREFIX_ALLOWLIST = ["MEMORY_", "RUST_"];

// stderr from the child is logged with a fixed-size ring buffer so a
// runaway loop can't flood the gateway's logs.
const STDERR_RING_CAPACITY = 64; // most recent N lines kept per flush cycle
const STDERR_RING_MAX_BYTES = 64 * 1024;
const STDERR_LINE_MAX_BYTES = 4 * 1024;
const STDERR_FLUSH_INTERVAL_MS = 5_000;

// OpenClaw contract name → agent-memory MCP tool name mapping.
const TOOL_NAME_MAP: Record<string, string> = {
  anolisa_memory_search: "memory_search",
  anolisa_memory_get: "mem_read",
  memory_observe: "memory_observe",
  memory_get_context: "memory_get_context",
};

/** Resolve `contractName` (what the OpenClaw layer calls) to the
 * native agent-memory tool name. Exported so the unit test exercises
 * the real table instead of restating it. */
export function resolveMcpToolName(contractName: string): string {
  return TOOL_NAME_MAP[contractName] ?? contractName;
}

/** Plain MCP `CallToolResult` shape used for `isError` detection. */
type CallToolResultLike = {
  content?: Array<{ type?: string; text?: string }>;
  isError?: boolean;
};

/** Build the env handed to the agent-memory child, masking everything
 * outside the allowlist. Plugin config overrides take precedence. */
export function buildChildEnv(
  parent: NodeJS.ProcessEnv,
  pluginEnv: Record<string, string>,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(parent)) {
    if (typeof v !== "string") continue;
    if (ENV_ALLOWLIST.has(k) || ENV_PREFIX_ALLOWLIST.some((p) => k.startsWith(p))) {
      out[k] = v;
    }
  }
  for (const [k, v] of Object.entries(pluginEnv)) {
    out[k] = v;
  }
  return out;
}

export class McpStdioClient {
  private proc: ChildProcess | null = null;
  private nextId = 1;
  private pending: Map<number, PendingCall> = new Map();
  private initialized = false;
  private disposed = false;
  private respawnAttempts = 0;
  private giveUp = false;
  private startingPromise: Promise<void> | null = null;
  private stoppingPromise: Promise<void> | null = null;
  private readonly config: AgentMemoryConfig;
  // Bounded ring buffer for child stderr so a chatty/looping subprocess
  // can't blow up the gateway's log volume.
  private stderrRing: string[] = [];
  private stderrRingBytes = 0;
  private stderrFlushTimer: NodeJS.Timeout | null = null;
  private stderrDroppedSinceLastFlush = 0;
  private stderrTruncatedSinceLastFlush = 0;

  constructor(config: AgentMemoryConfig) {
    this.config = config;
  }

  /** Lazy-start: spawn + initialize on first use. */
  private async ensureStarted(): Promise<void> {
    // A failed write can reject before the old worker exits. Its exit
    // handler must finish draining pending calls before we replace it.
    if (this.stoppingPromise) {
      await this.stoppingPromise;
    }
    if (this.disposed) {
      throw new Error("agent-memory client is disposed");
    }
    if (this.giveUp) {
      throw new Error(
        `agent-memory process repeatedly crashed; gave up after ${MAX_RESPAWN_ATTEMPTS} respawn attempts`,
      );
    }
    if (this.initialized && this.proc && !this.proc.killed) {
      return;
    }
    if (this.startingPromise) {
      return this.startingPromise;
    }
    this.startingPromise = this.doStart();
    try {
      await this.startingPromise;
    } finally {
      this.startingPromise = null;
    }
  }

  private async doStart(): Promise<void> {
    // A failed shutdown may still own a live worker. Do not overwrite its
    // handle or let two workers write to the same session.
    if (this.proc) {
      await this.stop();
      if (this.disposed) {
        throw new Error("agent-memory client is disposed");
      }
    }
    this.spawnProcess();

    try {
      // Send MCP initialize handshake.
      const initResult = await this.sendRaw("initialize", {
        protocolVersion: "2024-11-05",
        capabilities: {},
        clientInfo: {
          name: "openclaw-agent-memory-plugin",
          version: PLUGIN_VERSION,
        },
      });

      if (!initResult) {
        throw new Error("agent-memory initialize handshake returned no result");
      }

      // Send initialized notification (no response expected).
      await this.sendNotification("notifications/initialized");

      this.initialized = true;
      // Successful init: reset the respawn counter so the next crash
      // gets a full quota of retries again.
      this.respawnAttempts = 0;
    } catch (err) {
      // A failed handshake says nothing about whether the worker we just
      // spawned is alive — on a JSON-RPC error or an empty result it
      // usually is. `initialized` stays false, so the next tool call
      // would spawn a replacement and overwrite `this.proc`, orphaning
      // this worker where `stop()` can never reach it and leaving its
      // exit handler behind to skew the crash counter later. Release it
      // first, then surface the original handshake error untouched.
      await this.releaseWorker();
      throw err;
    }
  }

  /**
   * Tear down the current worker after a failed startup.
   *
   * Routes through `stop()` so the shutdown reuses the SIGTERM/SIGKILL
   * escalation that already guarantees the child is gone on return, and
   * marks the exit deliberate so it is not booked as a crash — a real
   * crash still reaches `handleExit()` on its own path, with `this.proc`
   * already cleared, and keeps its normal accounting.
   *
   * Never throws: a teardown failure must not mask the startup error the
   * caller is about to receive. Keep a live worker reachable if even the
   * forced retry fails so a later stop can finish the cleanup.
   */
  private async releaseWorker(): Promise<void> {
    if (!this.proc) {
      return;
    }
    try {
      await this.stop();
    } catch (err) {
      console.error("[agent-memory] shutdown after initialization failure failed:", err);
      const child = this.proc;
      if (!child || child.exitCode !== null || child.signalCode !== null) {
        return;
      }
      try {
        // A successful signal send does not mean the worker has exited.
        if (child.kill("SIGKILL")) {
          await once(child, "exit");
        }
      } catch (retryError) {
        console.error("[agent-memory] failed to terminate worker on retry:", retryError);
      }
    }
  }

  private spawnProcess(): void {
    const pluginEnv: Record<string, string> = {
      MEMORY_PROFILE: this.config.profile,
      MEMORY_MAX_READ_BYTES: String(this.config.maxReadBytes),
      MEMORY_MAX_WRITE_BYTES: String(this.config.maxWriteBytes),
      // Pin the session id + dir across every spawn (and across
      // lazy-start respawns) so a single OpenClaw plugin instance
      // looks like one session to agent-memory. Without this, every
      // crash-respawn would generate a fresh `ses_<ULID>` and
      // `mem_promote` would never find the previous scratch.
      MEMORY_SESSION_ID: this.config.sessionId,
      MEMORY_SESSION_DIR: this.config.sessionDir,
    };

    // Only set USER_ID if the config specifies one (agent-memory defaults to OS uid).
    if (this.config.userId) {
      pluginEnv.USER_ID = this.config.userId;
    }

    const env = buildChildEnv(process.env, pluginEnv);

    const child = spawn(this.config.binaryPath, ["serve"], {
      stdio: ["pipe", "pipe", "pipe"],
      env,
      detached: false,
    });
    this.attachChildListeners(child);
  }

  private attachChildListeners(child: ChildProcess): void {
    this.proc = child;

    // A failed write also emits an independent error on the pipe. The
    // write callback rejects the caller, but cannot consume this event.
    // Reap a worker that can no longer accept requests without replaying
    // calls that may already have taken effect.
    child.stdin?.on("error", () => {
      if (
        this.proc !== child ||
        this.deliberateStops.has(child) ||
        this.stoppingChild === child
      ) {
        return;
      }
      void this.terminateCurrent(false).catch((err) => {
        console.error("[agent-memory] failed to stop worker after stdin error", err);
      });
    });

    // Decode both child streams through the stream's own incremental UTF-8
    // decoder. A pipe can split one JSON-RPC reply anywhere, including inside
    // a multibyte character, and decoding each Buffer chunk on its own turns
    // both halves of that character into U+FFFD before JSON.parse ever runs —
    // silently corrupting Chinese text, accents and emoji in tool results.
    // setEncoding("utf8") keeps a trailing partial code point buffered until
    // its remaining bytes arrive; the newline framing in handleData is
    // unchanged. The decoder and partial frame belong to this worker.
    let partialFrame = "";
    child.stdout?.setEncoding("utf8");
    child.stdout?.on("data", (chunk: string) => {
      if (this.proc === child) {
        partialFrame = this.handleData(partialFrame + chunk);
      }
    });

    child.stderr?.setEncoding("utf8");
    child.stderr?.on("data", (chunk: string) => {
      if (this.proc === child) this.appendStderr(chunk);
    });

    child.on("exit", (code, signal) => {
      if (this.proc === child) this.handleExit(child, code, signal);
    });

    child.on("error", (err) => {
      if (this.proc === child) this.handleError(err);
    });
  }

  /** Call an MCP tool by OpenClaw contract name (auto-mapped). */
  async callTool(contractName: string, args: Record<string, unknown>): Promise<string> {
    return this.callToolByName(resolveMcpToolName(contractName), args);
  }

  /** Call an MCP tool by its native agent-memory name. */
  async callToolByName(name: string, args: Record<string, unknown>): Promise<string> {
    await this.ensureStarted();

    const result = await this.sendRaw(
      "tools/call",
      {
        name,
        arguments: args,
      },
      TOOL_TIMEOUT_MS[name] ?? DEFAULT_CALL_TIMEOUT_MS,
    );

    // MCP tools/call result shape:
    //   { content: [{type: "text", text: "..."}], isError?: boolean }
    const resultObj = result as CallToolResultLike | null;
    if (!resultObj?.content || !Array.isArray(resultObj.content)) {
      throw new Error(`agent-memory tool '${name}' returned unexpected result shape`);
    }

    const text = resultObj.content
      .filter((block) => block.type === "text" && typeof block.text === "string")
      .map((block) => block.text!)
      .join("\n");

    // MCP spec: isError:true means the tool ran but returned a domain
    // error (file not found, sandbox refusal, size cap exceeded, ...).
    // Throw so OpenClaw's caller can branch instead of mistaking the
    // error string for a successful payload.
    if (resultObj.isError === true) {
      throw new Error(`agent-memory tool '${name}' failed: ${text}`);
    }

    return text;
  }

  /** Send a JSON-RPC request and wait for the response. */
  private sendRaw(
    method: string,
    params?: Record<string, unknown>,
    timeoutOverrideMs?: number,
  ): Promise<unknown> {
    return new Promise((resolve, reject) => {
      if (!this.proc || this.proc.killed) {
        reject(new Error("agent-memory process not running"));
        return;
      }

      const id = this.nextId++;
      const request: JsonRpcRequest = {
        jsonrpc: "2.0",
        id,
        method,
        params,
      };

      const timeoutMs =
        timeoutOverrideMs ?? (method === "initialize" ? INIT_TIMEOUT_MS : DEFAULT_CALL_TIMEOUT_MS);
      const pending: PendingCall = {
        resolve,
        reject,
        timeout: setTimeout(() => {
          this.takePending(id)?.reject(
            new Error(`agent-memory call '${method}' timed out after ${timeoutMs}ms`),
          );
        }, timeoutMs).unref(),
      };
      this.pending.set(id, pending);

      const payload = JSON.stringify(request) + "\n";
      this.proc.stdin!.write(payload, (err) => {
        if (err) {
          this.takePending(id)?.reject(
            new Error(`Failed to write to agent-memory stdin: ${err.message}`),
          );
        }
      });
    });
  }

  /** Send a JSON-RPC notification (no id, no response expected). */
  private async sendNotification(
    method: string,
    params?: Record<string, unknown>,
  ): Promise<void> {
    if (!this.proc || this.proc.killed) {
      throw new Error("agent-memory process not running");
    }
    const notification: Record<string, unknown> = {
      jsonrpc: "2.0",
      method,
    };
    if (params !== undefined) {
      notification.params = params;
    }
    const payload = JSON.stringify(notification) + "\n";
    const stdin = this.proc.stdin!;
    // There is no reply to await, but startup still depends on delivery.
    return new Promise<void>((resolve, reject) => {
      stdin.write(payload, (err) => {
        if (err) {
          reject(new Error(`Failed to write '${method}' to agent-memory stdin: ${err.message}`));
        } else {
          resolve();
        }
      });
    });
  }

  /** Parse complete JSON-RPC frames and return the incomplete suffix. */
  private handleData(data: string): string {
    const lines = data.split("\n");
    const partial = lines.pop() ?? "";

    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) {
        continue;
      }
      try {
        const msg = JSON.parse(trimmed) as JsonRpcResponse;
        this.handleResponse(msg);
      } catch {
        // Not a JSON-RPC message; skip (could be debug output).
      }
    }
    return partial;
  }

  private takePending(id: number): PendingCall | undefined {
    const pending = this.pending.get(id);
    if (pending) {
      this.pending.delete(id);
      clearTimeout(pending.timeout);
    }
    return pending;
  }

  private rejectPendingCalls(message: string): void {
    // Promise reactions run later; deleting the current Map entry is safe.
    for (const id of this.pending.keys()) {
      this.takePending(id)?.reject(new Error(message));
    }
  }

  private handleResponse(msg: JsonRpcResponse): void {
    const pending = this.takePending(msg.id);
    if (!pending) {
      return;
    }

    if (msg.error) {
      pending.reject(
        new Error(`agent-memory JSON-RPC error ${msg.error.code}: ${msg.error.message}`),
      );
    } else {
      pending.resolve(msg.result ?? null);
    }
  }

  /** Append a stderr chunk to the ring buffer and arm the flush timer. */
  private appendStderr(chunk: string): void {
    for (const line of chunk.split(/\r?\n/)) {
      let trimmed = line.trim();
      if (!trimmed) continue;
      let bytes = Buffer.byteLength(trimmed, "utf8");
      if (bytes > STDERR_LINE_MAX_BYTES) {
        const encoded = Buffer.from(trimmed, "utf8");
        let start = encoded.length - STDERR_LINE_MAX_BYTES;
        // Keep a recent suffix without splitting a UTF-8 code point.
        while ((encoded[start] & 0xc0) === 0x80) start++;
        trimmed = encoded.toString("utf8", start);
        bytes = encoded.length - start;
        this.stderrTruncatedSinceLastFlush++;
      }
      while (
        this.stderrRing.length >= STDERR_RING_CAPACITY ||
        this.stderrRingBytes + bytes > STDERR_RING_MAX_BYTES
      ) {
        this.stderrRingBytes -= Buffer.byteLength(this.stderrRing.shift()!, "utf8");
        this.stderrDroppedSinceLastFlush++;
      }
      this.stderrRing.push(trimmed);
      this.stderrRingBytes += bytes;
    }
    if (!this.stderrFlushTimer) {
      this.stderrFlushTimer = setTimeout(() => this.flushStderr(), STDERR_FLUSH_INTERVAL_MS);
      this.stderrFlushTimer.unref();
    }
  }

  private flushStderr(): void {
    if (this.stderrFlushTimer) {
      clearTimeout(this.stderrFlushTimer);
      this.stderrFlushTimer = null;
    }
    if (this.stderrRing.length === 0) return;
    if (this.stderrDroppedSinceLastFlush > 0) {
      console.error(
        `[agent-memory stderr] (dropped ${this.stderrDroppedSinceLastFlush} earlier lines due to volume)`,
      );
      this.stderrDroppedSinceLastFlush = 0;
    }
    if (this.stderrTruncatedSinceLastFlush > 0) {
      console.error(
        `[agent-memory stderr] (truncated ${this.stderrTruncatedSinceLastFlush} oversized lines, keeping their most recent text)`,
      );
      this.stderrTruncatedSinceLastFlush = 0;
    }
    for (const line of this.stderrRing) {
      console.error(`[agent-memory stderr] ${line}`);
    }
    this.stderrRing = [];
    this.stderrRingBytes = 0;
  }

  /** Handle child process exit: reject all pending calls. The next
   * `ensureStarted()` will respawn unless we've crossed the cap. */
  private handleExit(child: ChildProcess, code: number | null, signal: string | null): void {
    this.initialized = false;
    this.proc = null;
    this.flushStderr();

    // Reject all pending calls so awaiters don't hang forever.
    this.rejectPendingCalls(
      `agent-memory process exited (code=${code ?? "unknown"}, signal=${signal ?? "none"})`,
    );

    // Count this as a crash if the exit was unexpected. SIGTERM /
    // SIGKILL from `stop()` are deliberate and don't count; teardown
    // triggered by a broken stdin pipe is not deliberate and must count.
    if (!this.deliberateStops.delete(child)) {
      this.respawnAttempts++;
      if (this.respawnAttempts >= MAX_RESPAWN_ATTEMPTS) {
        this.giveUp = true;
        console.error(
          `[agent-memory] crashed ${this.respawnAttempts} times; will not respawn further. Last exit code=${code}, signal=${signal}.`,
        );
      } else {
        console.error(
          `[agent-memory] child exited (code=${code}, signal=${signal}); will respawn on next tool call (attempt ${this.respawnAttempts + 1}/${MAX_RESPAWN_ATTEMPTS})`,
        );
      }
    }
  }

  private handleError(err: Error): void {
    this.initialized = false;
    this.proc = null;
    this.flushStderr();

    this.rejectPendingCalls(`agent-memory process error: ${err.message}`);
  }

  private deliberateStops = new WeakSet<ChildProcess>();
  private stoppingChild: ChildProcess | null = null;

  /** Permanently retire this plugin instance and shut down its worker. */
  async dispose(): Promise<void> {
    // In-flight hooks can continue after shutdown rejects or completes an RPC.
    // Retire before awaiting exit so their next query cannot restart this client.
    this.disposed = true;
    await this.stop();
  }

  /** Gracefully shut down the worker, allowing a later startup retry. */
  async stop(): Promise<void> {
    await this.terminateCurrent(true);
  }

  private async terminateCurrent(deliberate: boolean): Promise<void> {
    const child = this.proc;
    if (deliberate && child) {
      this.deliberateStops.add(child);
    }
    if (this.stoppingPromise) {
      return this.stoppingPromise;
    }
    if (!child || this.stoppingChild === child) {
      return;
    }
    this.stoppingChild = child;
    try {
      this.stoppingPromise = this.stopWorker(child);
      await this.stoppingPromise;
    } finally {
      this.stoppingPromise = null;
      if (this.stoppingChild === child) {
        this.stoppingChild = null;
      }
    }
  }

  private async stopWorker(child: ChildProcess): Promise<void> {
    this.initialized = false;

    try {
      await new Promise<void>((resolve, reject) => {
        const timeout = setTimeout(() => {
          if (child.exitCode === null && child.signalCode === null) {
            try {
              child.kill("SIGKILL");
            } catch (error) {
              // A timer callback must reject shutdown, not crash the host.
              onError(error instanceof Error ? error : new Error(String(error)));
            }
          }
        }, 2000);
        timeout.unref();

        const onExit = () => {
          clearTimeout(timeout);
          child.removeListener("error", onError);
          resolve();
        };
        const onError = (error: Error) => {
          clearTimeout(timeout);
          child.removeListener("exit", onExit);
          child.removeListener("error", onError);
          reject(error);
        };
        child.once("exit", onExit);
        child.once("error", onError);
        try {
          child.kill("SIGTERM");
          child.stdin?.end();
        } catch (error) {
          onError(error instanceof Error ? error : new Error(String(error)));
        }
      });
    } finally {
      // Settle requests even when termination fails. The exit handler owns
      // handle removal so releaseWorker can retry a failed signal.
      if (this.proc === child || this.proc === null) {
        this.rejectPendingCalls("agent-memory process stopped");
      }
    }
    this.flushStderr();
  }
}
