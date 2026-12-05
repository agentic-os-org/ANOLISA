import type { ClientContext, NewSessionRequest, ResumeSessionRequest } from "@agentclientprotocol/sdk";
import { openDeepSeekAcpSession } from "@anolisa/aw-sdk-deepseek-harness/acp";
import type { SourceSession } from "@anolisa/aw-sdk/sources";

declare const client: ClientContext;
declare const observer: SourceSession;
declare const create: NewSessionRequest;
declare const resume: ResumeSessionRequest;
declare const chooseResume: boolean;

const created = await openDeepSeekAcpSession(client, observer, create);
created.sessionId.toUpperCase();

const explicit = await openDeepSeekAcpSession(client, observer, { ...create, sessionId: undefined });
explicit.sessionId.toUpperCase();

const resumed = await openDeepSeekAcpSession(client, observer, resume);
resumed.sessionId.toUpperCase();
// @ts-expect-error The native resume response omits the session ID.
resumed.response.sessionId;

const params = chooseResume ? { ...create, sessionId: "saved" } : create;
const active = await openDeepSeekAcpSession(client, observer, params);
active.sessionId.toUpperCase();
// @ts-expect-error The response includes an ID only when a session was created.
active.response.sessionId;

declare const request: NewSessionRequest | ResumeSessionRequest;
(await openDeepSeekAcpSession(client, observer, request)).sessionId.toUpperCase();

const saved = { ...create, sessionId: "saved" };
const widened: NewSessionRequest = saved;
const restored = await openDeepSeekAcpSession(client, observer, widened);
restored.sessionId.toUpperCase();
// @ts-expect-error Widening the request type does not remove the native resume ID.
restored.response.sessionId;
