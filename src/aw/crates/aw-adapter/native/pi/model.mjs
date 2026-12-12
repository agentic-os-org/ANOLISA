/** Pi 1.3 retries the same public stream through its per-request fetch option. */
import { createHash, randomUUID } from "node:crypto";

const send = globalThis.fetch;

function blocked(reason) {
  // A transport exception would be retried as a connection failure by Pi.
  return Response.json({ error: { message: reason } }, {
    status: 400, headers: { "x-should-retry": "false" },
  });
}

export function checkedModelStream(stream, scope, getSessionId, check) {
  return (model, context, options) => {
    if (model.api !== "openai-completions" || options?.fetch !== undefined)
      throw new Error("AW Pi model checks require the native Chat Completions transport");
    const sessionId = getSessionId();
    const requestId = randomUUID();
    const execution = scope.execution;
    let attempt = 0;
    return stream(model, context, {
      ...options,
      async fetch(url, init) {
        const { body, signal } = init;
        try {
          scope.checkExecution(execution);
          signal?.throwIfAborted();
          if (typeof body !== "string" || new Headers(init.headers).has("content-encoding"))
            return blocked("AW requires an unencoded JSON body");
          const allowed = await check({
            event: "model.before_request",
            session_id: sessionId,
            model_request: {
              request_id: requestId, attempt: ++attempt, api: "chat-completions",
              model: JSON.parse(body).model,
              body_sha256: createHash("sha256").update(body).digest("hex"),
            },
          }, signal);
          scope.checkExecution(execution);
          signal?.throwIfAborted();
          if (getSessionId() !== sessionId) return blocked("AW Pi session changed");
          if (!allowed) return blocked("Blocked by AW policy");
        } catch {
          signal?.throwIfAborted();
          return blocked("AW model check failed");
        }
        return send(url, { ...init, body, redirect: "error" });
      },
    });
  };
}
