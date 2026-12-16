import type { AcpPermissionOption, AcpPermissionResponse, ApprovalPresenter } from "@anolisa/aw-sdk";
import type { Context } from "@deepseek-ai/cordis";

export interface DeepSeekBridgeOptions {
  configFile: string;
  descriptorFile?: string;
  target?: string;
  executable?: string;
  attachTimeoutMs?: number;
}

export const name: "aw-deepseek-cordis";
export const inject: ["tools", "workingDirectory"];
export function apply(ctx: Context, options: DeepSeekBridgeOptions): Promise<void>;

/** Wrap each application-owned request in runTask. */
export function createDeepSeekBridge(options: DeepSeekBridgeOptions & {
  /** The dedicated, unconnected ACP 1.4.0 ClientApp paired with this Cordis plugin. */
  acpClient?: {
    onConnect(handler: (connection: { signal: AbortSignal; close(): void }) => void): unknown;
    onRequest(method: "session/request_permission", handler: (request: {
      params: { sessionId: string; toolCall: { toolCallId: string }; options: readonly AcpPermissionOption[] };
      signal: AbortSignal;
    }) => Promise<AcpPermissionResponse>): unknown;
  };
  onApprovalRequested?: ApprovalPresenter;
}): Promise<{
  plugin: { name: string; inject: string[]; apply(ctx: Context): void };
  runTask<T>(sessionId: string, work: () => T | Promise<T>, options?: { signal?: AbortSignal; cwd?: string }): Promise<T>;
  close(): Promise<void>;
}>;
