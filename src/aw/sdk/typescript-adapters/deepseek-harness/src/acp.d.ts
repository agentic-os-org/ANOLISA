import type { ClientContext, CloseSessionResponse, NewSessionRequest, NewSessionResponse, ResumeSessionRequest, ResumeSessionResponse } from "@agentclientprotocol/sdk";
import type { SourceSession } from "@anolisa/aw-sdk/sources";

type Client = Pick<ClientContext, "request">;
type Observer = Pick<SourceSession, "sessionEnd">;
type CreateRequest = NewSessionRequest & { sessionId?: undefined };

interface ActiveSession {
  /** Native session ID, preserved across resume. */
  readonly sessionId: string;
  /** Original ACP activation response, including native configuration options. */
  readonly response: NewSessionResponse | ResumeSessionResponse;
  /** Share the single native close and observation for this activation. */
  close(): Promise<CloseSessionResponse>;
}

/** Open or resume an ACP session. Use the handle's sessionId for either operation. */
export function openDeepSeekAcpSession(
  agent: Client, observer: Observer, params: CreateRequest | ResumeSessionRequest,
): Promise<ActiveSession>;
