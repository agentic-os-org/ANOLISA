import type { AcpPermissionOption, AcpPermissionResponse, ApprovalPresenter } from "@anolisa/aw-sdk";
import type { Context } from "@deepseek-ai/cordis";

/** Preinstall during Cordis boot, then wrap each complete native Bridge request. */
export function createDeepSeekBridge(options: {
  configFile: string;
  descriptorFile?: string;
  target?: string;
  executable?: string;
  attachTimeoutMs?: number;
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
