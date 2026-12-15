/** Project model-produced identities without retaining completed native call history. */
import { randomUUID } from "node:crypto";

export function modelProducer(scope, captureArguments, bindArguments = () => true, track = () => true) {
  const pending = new Map();
  return {
    claim(context) {
      const source = pending.get(context.toolCall.id);
      if (!source && !track(context.toolCall.name)) return;
      if (!source || source.object !== context.toolCall ||
          source.name !== context.toolCall.name ||
          (source.arguments !== null && source.arguments !== JSON.stringify(context.toolCall.arguments)))
        throw new Error("AW rejected an unknown, duplicate or changed Pi model invocation");
      pending.delete(context.toolCall.id);
      return source.raw;
    },
    retire(callId) { pending.delete(callId); },
    clear() { pending.clear(); },
    wrap(stream) {
      return async (...args) => {
        const execution = scope.execution;
        scope.checkExecution(execution);
        const response = await stream(...args);
        const identities = new Map();
        // Other transports may synthesize deltas from already decoded arguments.
        const responses = captureArguments && args[0]?.api === "openai-responses";
        const argumentsByIndex = new Map();
        let argumentBytes = 0;
        let completion;
        const project = (message) => ({ ...message, content: message.content.map((block, index) => {
          if (block.type !== "toolCall") return block;
          if (!identities.has(index)) identities.set(index, randomUUID());
          return { ...block, id: identities.get(index) };
        }) });
        const result = () => {
          // Stream and result consumers must share the same produced object.
          if (!completion) completion = (async () => {
            try {
              const message = await response.result();
              const final = project(message);
              // A late response cannot populate identities for a later prompt.
              scope.checkExecution(execution);
              if (final.stopReason === "toolUse") {
                const calls = final.content.filter(block => block.type === "toolCall" && track(block.name));
                if (calls.length && pending.size + scope.invocations.size + calls.length > scope.invocationLimit)
                  throw new Error("AW model invocation capacity exceeded");
                for (const [index, call] of final.content.entries()) {
                  if (call.type !== "toolCall" || !track(call.name)) continue;
                  const raw = argumentsByIndex.get(index)?.join("");
                  const verified = raw === message.content[index][Symbol.for("aw.pi.rawArguments")];
                  pending.set(call.id, { object: call, name: call.name,
                    arguments: bindArguments(call.name) ? JSON.stringify(call.arguments) : null,
                    raw: verified ? raw : undefined });
                }
              }
              return final;
            } catch (error) {
              // A rejected native model response belongs to this prompt.
              // The attached bridge still checks each call against its own source.
              if (scope.attached === undefined) scope.failed = true;
              throw error;
            }
          })();
          return completion;
        };
        return {
          result,
          async *[Symbol.asyncIterator]() {
            for await (const event of response) {
              if (responses && event.type === "toolcall_delta" &&
                  event.partial?.content[event.contentIndex]?.name === "bash") {
                if (typeof event.delta !== "string")
                  throw new Error("Pi approval requires JSON argument text");
                argumentBytes += Buffer.byteLength(event.delta);
                if (argumentBytes > 1024 * 1024)
                  throw new Error("Pi approval arguments exceed the native input limit");
                if (!argumentsByIndex.has(event.contentIndex)) argumentsByIndex.set(event.contentIndex, []);
                argumentsByIndex.get(event.contentIndex).push(event.delta);
              }
              if (event.type === "done" || event.type === "error") {
                const message = await result();
                yield { ...event, [event.type === "done" ? "message" : "error"]: message };
              } else {
                yield event.partial ? { ...event, partial: project(event.partial) } : event;
              }
            }
          },
        };
      };
    },
  };
}
