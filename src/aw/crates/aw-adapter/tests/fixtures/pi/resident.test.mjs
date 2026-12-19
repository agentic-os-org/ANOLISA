/** Exercise real Pi session guards and scope retirement without a service. */
import assert from "node:assert/strict";
import test from "node:test";
import { runWorker } from "../../../native/pi/resident.mjs";
import { Scope } from "../../../native/pi/scope.mjs";

class Agent {
  subscribe() { return () => {}; }
  streamFunction() {}
  abort() {}
  prompt() {}
  continue() {}
  hasQueuedMessages() { return false; }
}

class AgentSession {
  agent = new Agent();
  extensionRunner = { createContext: () => ({ cwd: process.cwd() }) };
  sessionManager = { getCwd: process.cwd, getSessionId: () => "session" };
  hasExtensionHandlers() { return false; }
  prompt() { return "native result"; }
  abort() {}
  dispose() {}
}

for (const fault of ["session.end", "close", "release", "dispose", "abort", "timeout"]) {
  test(`Pi retires a session after ${fault} fails`, async (t) => {
    const ending = Promise.withResolvers();
    const timeout = fault === "session.end" || fault === "timeout";
    if (timeout) t.mock.timers.enable({ apis: ["setTimeout"] });
    const actions = [];
    const nativeError = new Error(fault);
    let first = true;
    const startup = { resident_policy_reload: true, hooks: [
      { event: "session.end", step: "observe", on_error: "report", budget_ms: 100 },
      { event: "input.submit", step: "guard", on_error: "block", budget_ms: 100 },
    ] };
    const createScope = () => {
      const scope = new Scope(startup);
      const failing = first;
      scope.command = async (action, value, timeout, hook) => {
        actions.push(hook?.event ?? action);
        if (failing && (action === fault || (fault === "dispose" && action === "close")))
          throw new Error("unconfirmed cleanup");
        if (failing && fault === "session.end" && hook?.event === fault) {
          ending.resolve();
          return new Promise(() => {});
        }
        if (hook?.event === "input.submit" && !hook.close_event)
          return { code: 0, stdout: '{"block":true,"reason":"policy denial"}' };
        if (action === "policy")
          return { code: 0, stdout: JSON.stringify({ ...startup, policy_revision: "a".repeat(64) }) };
        if (action === "activate")
          return { code: 0, stdout: JSON.stringify({ invocations: { invocations_per_binding: 1 },
            watch: { interval_ms: 2000, policy_revision: "a".repeat(64) } }) };
        return { code: 0, stdout: action === "open" ? "{}" : "" };
      };
      return scope;
    };
    await runWorker({
      createSession() {
        const session = new AgentSession();
        if (first && ["abort", "dispose"].includes(fault))
          session[fault] = () => { throw nativeError; };
        if (first && fault === "timeout") session.abort = () => {
          ending.resolve();
          return new Promise(() => {});
        };
        first = false;
        return { session };
      },
      async runWorker({ createSession, closeSession }) {
        const { session, close } = await createSession();
        const closing = close();
        if (timeout) {
          await ending.promise;
          t.mock.timers.tick(12000);
        }
        if (["abort", "dispose"].includes(fault))
          await assert.rejects(closing, error => error === nativeError);
        else if (fault === "timeout") await assert.rejects(closing, /teardown deadline/);
        else await closing;
        await closeSession(session);
        assert.equal(actions.filter(action => action === "close").length, 1);
        assert.equal(actions.includes("release"), ["session.end", "release"].includes(fault));
        assert.throws(() => session.agent.streamFunction(), /closed/);
        await assert.rejects(session.prompt("late"), /closed/);
        const next = await createSession();
        await assert.rejects(next.session.prompt("protected"), /policy denial/);
        await next.close();
      },
    }, { AgentSession }, { Agent }, [], { startup, createScope, ready: async () => {} });
  });
}
