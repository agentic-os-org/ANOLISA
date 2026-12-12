/** Forward only the proposed tool call from an Antigravity CLI command Hook. */
import { observeCommand } from "./observe-command.mjs";

await observeCommand(["tool.before"], (callback) => {
  const { hookEventName, conversationId, toolCall } = callback;
  if (hookEventName !== "PreToolUse" || !toolCall)
    throw new Error("Expected an Antigravity CLI PreToolUse Hook");
  const { id, name, args } = toolCall;
  if (typeof id !== "string" || !id.trim())
    throw new Error("Missing native tool call ID");
  if (!args || typeof args !== "object" || Array.isArray(args))
    throw new Error("Expected a tool argument object");
  return {
    sessionId: conversationId,
    emit: (session) => session.beforeTool(name, args, { callId: id }),
  };
});
