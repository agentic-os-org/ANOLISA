/** Exercise real Pi session guards and scope retirement without a service. */
import assert from "node:assert/strict";
import test from "node:test";
import { inspect } from "node:util";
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

function success(action, startup) {
  if (action === "policy")
    return { code: 0, stdout: JSON.stringify({ ...startup, policy_revision: "a".repeat(64) }) };
  if (action === "activate")
    return { code: 0, stdout: JSON.stringify({ invocations: { invocations_per_binding: 1 },
      watch: { interval_ms: 2000, policy_revision: "a".repeat(64) } }) };
  return { code: 0, stdout: action === "open" ? "{}" : "" };
}

for (const fault of ["factory", "activate", "custom close"]) {
  test(`Pi preserves ${fault} and cleanup errors and accepts a new session`, async () => {
    const startup = { resident_policy_reload: true, hooks: [] };
    const factoryError = new Error("factory failed");
    let first = true;
    const actions = [];
    const createScope = () => {
      const scope = new Scope(startup);
      scope.command = async action => {
        actions.push(action);
        if (first && action === "close" && fault === "custom close")
          throw new Error("AW task release failed; worker restart required");
        if (first && (action === "close" || action === fault)) return { code: 1 };
        return success(action, startup);
      };
      return scope;
    };
    await runWorker({
      createSession() {
        if (first && fault !== "activate") throw factoryError;
        return { session: new AgentSession() };
      },
      async runWorker({ createSession }) {
        await assert.rejects(createSession(), error => {
          assert(error instanceof AggregateError);
          assert.equal(error.errors.length, 2);
          const [original, cleanup] = error.errors;
          if (fault === "activate") assert.equal(original.message, "AW task handoff acknowledgement failed");
          else assert.equal(original, factoryError);
          assert.equal(cleanup.message,
            "AW task release failed; session retired and worker remains usable for new sessions");
          assert.doesNotMatch([error.message, original.message, cleanup.message, inspect(error)].join("\n"),
            /worker restart required/);
          assert.match(error.message, /session retired and worker remains usable for new sessions/);
          return true;
        });
        assert.equal(actions.filter(action => action === "close").length, 1);
        assert(!actions.includes("release"));
        first = false;
        const next = await createSession();
        assert.equal(await next.session.prompt("next"), "native result");
        await next.close();
        assert.deepEqual(actions.slice(-2), ["close", "release"]);
      },
    }, { AgentSession }, { Agent }, [], { startup, createScope, ready: async () => {} });
  });
}

test("default and Qoder scopes retain their restart requirement after failed handoff cleanup", async () => {
  for (const adapter of [undefined, "qoder-sdk"]) {
    const scope = new Scope({}, adapter);
    scope.handle = {};
    scope.command = async () => ({ code: 1 });
    await assert.rejects(scope.acknowledge(), { message: "AW task release failed; worker restart required" });
    await assert.rejects(scope.close(), error => error === scope.releaseError);
  }
});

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
        return success(action, startup);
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
