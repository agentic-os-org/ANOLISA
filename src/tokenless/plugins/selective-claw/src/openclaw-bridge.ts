export { TokenBudgetExceededError } from "./budget-error.js";

export type AgentMessage = {
  role: string;
  content?: any;
  summary?: string;
  timestamp?: number;
  toolCallId?: string;
  toolUseId?: string;
  toolName?: string;
  isError?: boolean;
};

/** Map a host message to the role used by archival storage and turn grouping. */
export function normalizeMessageRole(role: string): "system" | "user" | "assistant" | "tool" {
  if (role === "toolResult" || role === "tool_result") return "tool";
  if (role === "system" || role === "user" || role === "assistant" || role === "tool") {
    return role;
  }
  return "user";
}

export function transcriptSummary(message: AgentMessage): string | undefined {
  if ((message.role === "branchSummary" || message.role === "compactionSummary") &&
      typeof message.summary === "string") {
    return message.summary;
  }
  return undefined;
}

export type ContextEngineInfo = {
  id: string;
  name: string;
  version: string;
  ownsCompaction?: boolean;
};

export type AssembleResult = {
  messages: AgentMessage[];
  estimatedTokens: number;
  systemPromptAddition?: string;
};

export type BootstrapResult = {
  bootstrapped: boolean;
  importedMessages: number;
  reason?: string;
};

export type CompactResult = {
  ok: boolean;
  compacted: boolean;
  reason?: string;
};

export type IngestResult = {
  ingested: boolean;
};

export type ContextEngine = {
  info: ContextEngineInfo;
  bootstrap(params: {
    sessionId: string;
    sessionKey?: string;
    messages?: AgentMessage[];
  }): Promise<BootstrapResult>;
  ingest(params: {
    sessionId: string;
    sessionKey?: string;
    message: AgentMessage;
  }): Promise<IngestResult>;
  /** @throws {TokenBudgetExceededError} When the protected recent tail exceeds the budget. */
  assemble(params: {
    sessionId: string;
    sessionKey?: string;
    messages: AgentMessage[];
    tokenBudget?: number;
    prompt?: string;
  }): Promise<AssembleResult>;
  compact(params: {
    sessionId: string;
    sessionKey?: string;
    tokenBudget?: number;
    force?: boolean;
  }): Promise<CompactResult>;
  afterTurn?(params: {
    sessionId: string;
    sessionKey?: string;
    messages?: AgentMessage[];
  }): Promise<void>;
};

export type OpenClawPluginApi = {
  config?: any;
  pluginConfig?: Partial<import("./types.js").SelectiveClawConfig>;
  runtime?: any;
  logger?: any;
  registerContextEngine: (
    id: string,
    factory: () => ContextEngine | Promise<ContextEngine>,
  ) => void;
  [key: string]: any;
};
