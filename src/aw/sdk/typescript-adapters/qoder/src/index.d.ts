import type { Admission, Availability, Capabilities, Routes, Task } from "@anolisa/aw-sdk";

/** Identity used by the public-Hook deployment descriptor. */
export const qoderProfile: Readonly<Pick<Capabilities, "adapter" | "version" | "entrypoint">>;
export function qoderCapabilities(
  inputEnabled: boolean,
  sessionStartEnabled?: boolean,
): Capabilities;
/** Confirm negotiated routes for an Instance wired through qoderOptions. */
export function qoderInstallRoutes(
  routes: Routes,
  inputEnabled: boolean,
  sessionStartEnabled?: boolean,
): boolean;

export function qoderOptions<T extends object>(
  task: Task | Admission,
  options?: T,
): {
  options: T;
  bind<Q extends { interrupt(): Promise<unknown> }>(query: Q): Q;
  readonly failure?: Error;
};

export interface NativeQuery extends AsyncIterable<unknown> {
  interrupt(): Promise<unknown>;
  close(): Promise<void>;
}

/** Route a connected HTTP, SSE or mcporter client through the resident MCP boundary. */
export function createQoderRemoteMcpServer<S>(
  bridge: { createRemoteMcpServer(options: object,
    callTool: (tool: string, input: Record<string, unknown>, signal: AbortSignal) => Promise<unknown>): Promise<S> },
  options: {
    server: string;
    version?: string;
    awSite?: string;
    parentIdentity?: "query";
    tools: readonly { name: string; description: string; inputSchema: object;
      handler?: never; [field: string]: unknown }[];
    callTool: (request: { server: string; tool: string; arguments: Record<string, unknown> },
      options: { signal: AbortSignal }) => Promise<{ content: readonly unknown[];
        structuredContent?: object; isError?: boolean }>;
  },
): Promise<S>;

export interface QoderBridge<Q extends NativeQuery, I> {
  readonly state: "detached" | "ready" | "unavailable" | "closed";
  readonly lastError?: Error;
  query(input: I): Q;
  close(): Promise<void>;
}

/** Preinstall public Hooks; obtain the immutable Scope at the first configured boundary. */
export function createQoderBridge<
  I extends { options?: object },
  Q extends NativeQuery,
>(options: {
  configFile: string;
  /** Trusted deployment hints bound to the exact configFile bytes. */
  descriptorFile?: string;
  query: (input: I) => Q;
  /** Defaults to native_fallback; applicable enabled required events need required mode. */
  availability?: Availability;
  target?: string;
  executable?: string;
  attachTimeoutMs?: number;
  cwd?: string;
  environment?: Record<string, string>;
}): Promise<QoderBridge<Q, I>>;

/** Single-use approvals for direct foreground Bash on the pinned SDK/Worker. */
export function createQoderBashBridge(options: {
  configFile: string;
  descriptorFile?: string;
  target?: string;
  executable?: string;
  sdkEntry?: string;
  cwd?: string;
  environment?: Record<string, string>;
  onApprovalRequested: NonNullable<import("@anolisa/aw-sdk").InstanceOptions["onApprovalRequested"]>;
}): Promise<{
  query(input: { prompt: string; options: {
    auth: object; cwd?: string; model?: string; maxTurns?: number; abortController?: AbortController;
    allowedTools?: string[]; disallowedTools?: string[];
    permissionRules?: { allow?: string[]; deny?: string[]; ask?: string[] };
    canUseTool?: (name: string, input: Record<string, unknown>, context: { signal: AbortSignal; toolUseID: string }) =>
      Promise<{ behavior: "allow"; updatedInput?: Record<string, unknown> } | { behavior: "deny"; message: string }>;
  } }): Promise<AsyncIterable<unknown> & { close(): Promise<void> }>;
  close(): Promise<void>;
}>;
