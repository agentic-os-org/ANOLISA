/** Scope the identity of an admitted tool to its native operation. */
import { AsyncLocalStorage } from "node:async_hooks";
import { types } from "node:util";

const current = new AsyncLocalStorage();

export function currentExecutionContext() {
  return current.getStore()?.identity;
}

// The Service uses the acknowledged child Scope ID as its task ID.
export function admittedTaskId(task) {
  return task?._activeScope() ? task.binding.instance_id : undefined;
}

export function runToolExecution({ taskId, sessionId, callId, toolName }, fn) {
  if (!taskId) return current.run(undefined, fn);
  const step = {
    identity: Object.freeze({ taskId, sessionId, callId, toolName }),
  };
  // Async resources can retain the store after run() restores the caller.
  async function settle(result) {
    try {
      return await result;
    } finally {
      step.identity = undefined;
    }
  }
  let pending = false;
  try {
    const result = current.run(step, fn);
    pending = types.isPromise(result);
    return pending ? settle(result) : result;
  } finally {
    if (!pending) step.identity = undefined;
  }
}
