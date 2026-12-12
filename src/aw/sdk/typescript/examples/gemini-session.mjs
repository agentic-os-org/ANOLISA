/** Map Gemini CLI command Hooks to independent AW session observations. */
import { observeCommand } from "./observe-command.mjs";

await observeCommand(["session.start", "session.end"], (callback) => {
  const { session_id: sessionId, hook_event_name: event, reason } = callback;
  if (event === "SessionStart")
    return { sessionId, emit: (session) => session.sessionStart() };
  if (event === "SessionEnd")
    return { sessionId, emit: (session) => session.sessionEnd(reason) };
  throw new Error("Expected a Gemini CLI session Hook");
});
