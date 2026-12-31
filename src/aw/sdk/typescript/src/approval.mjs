/** Single-use ACP v1 presentation and Service-owner callback delivery. */
import { setTimeout as delay } from "node:timers/promises";
import { checkedReplacement } from "./source-helpers.mjs";
import { AwError, rpc, parseExactJson } from "./transport.mjs";

const version = "aw-approval/v1alpha1";
const invalid = () => new AwError("invalid_acp_permission");

export { parseExactJson as parseApprovalInput } from "./transport.mjs";

/** A frozen native execution must still represent every original JSON value. */
export function checkNativeApprovalInput(raw, input, nativeNumbers = false) {
  checkedReplacement(raw, input, false, nativeNumbers);
}

export function encodeApprovalInput(input) {
  return JSON.stringify(input, (_key, value) => {
    if (typeof value === "number" && (
      !Number.isFinite(value) || Object.is(value, -0) ||
      (Number.isInteger(value) && !Number.isSafeInteger(value))
    )) throw new AwError("approval_input_not_lossless");
    return value;
  });
}

export function toAcpPermissionRequest(request) {
  const call = request.toolCall;
  const scope = { cwd: call.cwd };
  for (const [source, key] of [
    [call, "nativeName"],
    [call, "requestedPermissions"],
    [request, "reasonCode"],
    [request, "reason"],
  ]) {
    if (Object.hasOwn(source, key)) scope[key] = source[key];
  }
  // A JSON property list also orders numeric-looking permission categories lexically.
  const displayKeys = [
    ...new Set([
      ...Object.keys(scope),
      ...Object.keys(scope.requestedPermissions ?? {}),
    ]),
  ].sort();
  const text =
    "Approval scope\n" +
    JSON.stringify(scope, displayKeys, 2) +
    "\n\nTool input (JSON)\n" +
    call.rawInputJson;
  const rawInput = parseExactJson(call.rawInputJson);
  return {
    sessionId: request.sessionId,
    toolCall: {
      toolCallId: call.toolCallId,
      title: call.name,
      rawInput,
      ...(call.cwd === null ? {} : { locations: [{ path: call.cwd }] }),
      content: [{ type: "content", content: { type: "text", text } }],
    },
    options: [
      { optionId: "allow-once", kind: "allow_once", name: "Allow once" },
      { optionId: "reject-once", kind: "reject_once", name: "Reject once" },
    ],
  };
}

export class SingleUseAcpOptions {
  #choices;
  constructor(choices) {
    this.#choices = choices;
  }
  static fromNative(options) {
    if (!Array.isArray(options)) throw invalid();
    const seen = new Set(),
      choices = new Map();
    for (const option of options) {
      if (
        !option ||
        typeof option.optionId !== "string" ||
        typeof option.name !== "string" ||
        seen.has(option.optionId)
      )
        throw invalid();
      seen.add(option.optionId);
      if (["allow_always", "reject_always"].includes(option.kind)) continue;
      if (
        !["allow_once", "reject_once"].includes(option.kind) ||
        choices.has(option.kind)
      )
        throw invalid();
      choices.set(option.kind, option.optionId);
    }
    if (choices.size !== 2) throw invalid();
    return new SingleUseAcpOptions(choices);
  }
  response(decision) {
    if (decision === "cancelled") return { outcome: { outcome: "cancelled" } };
    if (!this.#choices.has(decision)) throw invalid();
    return {
      outcome: { outcome: "selected", optionId: this.#choices.get(decision) },
    };
  }
}

export function resolveAcpPermissionResponse(
  requestId,
  offeredOptions,
  response,
) {
  if (
    typeof requestId !== "string" ||
    !/^[!-~]{1,128}$/.test(requestId) ||
    !Array.isArray(offeredOptions) ||
    offeredOptions.length !== 2 ||
    !response ||
    typeof response !== "object" ||
    Array.isArray(response)
  )
    throw invalid();
  const options = SingleUseAcpOptions.fromNative(offeredOptions);
  const body = response.outcome;
  if (
    !body ||
    typeof body !== "object" ||
    Array.isArray(body) ||
    Object.keys(response).some((k) => !["outcome", "_meta"].includes(k))
  )
    throw invalid();
  for (const decision of ["cancelled", "allow_once", "reject_once"]) {
    const expected = options.response(decision).outcome;
    if (
      Object.keys(body).every(
        (k) => k === "_meta" || Object.hasOwn(expected, k),
      ) &&
      Object.entries(expected).every(([k, v]) => body[k] === v)
    )
      return { version, requestId, decision };
  }
  throw invalid();
}

/** Poll once per iteration; a human callback never owns an open Service socket. */
export async function presentApprovals(
  endpoint,
  identity,
  instanceId,
  callback,
  signal,
) {
  const active = new Map();
  const call = async (op) =>
    (
      await rpc(
        endpoint,
        identity,
        { ...op, instance_id: instanceId },
        2000,
        signal,
      )
    ).result;
  const respond = async (request, controller) => {
    const id = request.requestId;
    let response;
    try {
      const result = await callback(request, controller.signal);
      response =
        typeof result === "string"
          ? { version, requestId: id, decision: result }
          : result;
      if (
        response?.requestId !== id ||
        response.version !== version ||
        !["allow_once", "reject_once", "cancelled"].includes(response.decision)
      )
        throw invalid();
    } catch {
      response = { version, requestId: id, decision: "cancelled" };
    }
    if (!controller.signal.aborted && !signal.aborted)
      await call({ method: "approval_reply", response });
  };
  let backoff = 40;
  try {
    while (!signal.aborted) {
      let next;
      try {
        next = await call({
          method: "approval_next",
          active: [...active.keys()],
        });
        backoff = 40;
      } catch (error) {
        if (!["ETIMEDOUT", "ECONNRESET", "EPIPE", "connection_limit"].includes(error.code))
          throw error;
        await delay(backoff, undefined, { signal });
        backoff = Math.min(500, backoff * 2);
        continue;
      }
      const { request, cancelled } = next;
      for (const id of cancelled) {
        active.get(id)?.abort();
        active.delete(id);
      }
      if (request && !active.has(request.requestId)) {
        const id = request.requestId;
        const controller = new AbortController();
        active.set(id, controller);
        void respond(request, controller)
          .catch(() => controller.abort())
          .finally(() => active.delete(id));
      }
      await delay(40, undefined, { signal });
    }
  } finally {
    const replies = [];
    for (const [requestId, controller] of active) {
      controller.abort();
      replies.push(
        rpc(
          endpoint,
          identity,
          {
            method: "approval_reply",
            instance_id: instanceId,
            response: { version, requestId, decision: "cancelled" },
          },
          2000,
        ),
      );
    }
    await Promise.allSettled(replies);
  }
}
