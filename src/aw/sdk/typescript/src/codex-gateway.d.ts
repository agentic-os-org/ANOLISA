/** Operator-reviewed native hashes from one installation of the installed AW command Hooks. */
export type CodexHookPins = Record<"user_prompt_submit" | "pre_tool_use" | "post_tool_use", string>
  & Partial<Record<"session_start" | "stop", string>>;

/**
 * Render native trust entries for the same definitions at group zero in a fresh home.
 * Pass the canonical physical home path (resolve symlinks with `realpath` first)
 * so the generated key matches Codex's physical `hooks.json` lookup.
 */
export function reviewedHookTrust(home: string, pins: CodexHookPins): string;

/** Append the five local Responses provider settings to the configured Codex target. */
export function gatewayArgs(
  port: number,
  options: { provider: string; name: string; envKey: string },
): string[];

/**
 * Scan each string result and input_text block once. changed counts modified
 * strings. Inline images require allowImageOutput: true, pass through with
 * their original bytes and do not affect counts.
 */
export function forwardCodexResponses<T>(
  request: Record<string, unknown>,
  redactText: (text: string) => string,
  forward: (request: Record<string, unknown>, counts: { scanned: number; changed: number }) => T,
  options?: { allowImageOutput?: boolean },
): T;

/**
 * Bind one logical inference to an admitted SDK session. Pass the authenticated
 * thread ID on each attempt. Forward the supplied UTF-8 body exactly once.
 */
export function createCodexResponsesSender(
  session: import("./sources.js").SourceSession,
  options?: { turnId?: string; signal?: AbortSignal },
): <T>(
  request: Record<string, unknown>,
  redactText: (text: string) => string,
  forward: (body: string, counts: { scanned: number; changed: number }) => T,
  options: { threadId: string; allowImageOutput?: boolean },
) => Promise<Awaited<T>>;
