/** Close one live DeepSeek ACP session and observe its native acknowledgement. */
import { randomUUID } from "node:crypto";

export async function openDeepSeekAcpSession(agent, observer, params) {
  const activation = { ...params };
  const resumed = activation.sessionId !== undefined;
  const response = await agent.request(resumed ? "session/resume" : "session/new", activation);
  const sessionId = resumed ? activation.sessionId : response.sessionId;
  const sessionEpoch = randomUUID();
  let closing;

  async function close() {
    const receipt = await agent.request("session/close", { sessionId });
    try {
      await observer.sessionEnd("acp_session_closed", { sessionId, sessionEpoch });
    } catch (error) {
      // The native session has closed. Report an observer failure without replaying it.
      process.stderr.write(`AW DeepSeek ACP session.end observation failed: ${error?.name ?? "Error"}\n`);
    }
    return receipt;
  }

  return { sessionId, response, close: () => (closing ??= close()) };
}
