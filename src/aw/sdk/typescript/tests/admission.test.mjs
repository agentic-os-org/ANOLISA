import test from "node:test";
import assert from "node:assert/strict";
import { Admission } from "../src/admission.mjs";
import { diagnostics, AwError } from "../src/transport.mjs";
import { TaskScope } from "../src/task-scope.mjs";

const deferred = () => Promise.withResolvers();
function fixture(state = "detached") {
  const opened = deferred();
  const task = { routes: {}, async close() {} };
  let taskSignal;
  const instance = {
    state,
    options: {
      availability: "required",
      capabilities: { events: { "tool.before": [] } },
    },
    async task({ signal }) {
      taskSignal = signal;
      return opened.promise;
    },
  };
  const admission = new Admission(instance, {
    events: ["tool.before"],
    timeoutMs: 1000,
  });
  return {
    admission,
    instance,
    opened,
    task,
    get taskSignal() {
      return taskSignal;
    },
  };
}

test("an explicit empty startup policy survives until task routes arrive", () => {
  const { instance, admission } = fixture();
  assert.equal(admission.startupRoutes, undefined);
  const empty = new Admission(instance, { events: ["tool.before"], toolPolicy: {} });
  assert.equal(empty.startupRoutes.explicit_hooks, true);
  assert.deepEqual(empty.startupRoutes.hooks, []);
  assert.deepEqual(empty.initial.hooks, []);
});

for (const cancelled of ["first", "second"]) {
  test(
    `only the ${cancelled} admission waiter is cancelled`,
    { timeout: 3000 },
    async () => {
      const f = fixture();
      const controller = new AbortController();
      const first = f.admission.prepare(
        cancelled === "first" ? controller.signal : undefined,
      );
      const second = f.admission.prepare(
        cancelled === "second" ? controller.signal : undefined,
      );
      const rejected = assert.rejects(
        cancelled === "first" ? first : second,
        /cancelled/,
      );
      controller.abort(new Error("cancelled"));
      await rejected;
      try {
        f.instance.state = "ready";
        f.opened.resolve(f.task);
        await (cancelled === "first" ? second : first);
        await f.admission.prepare();
        assert.equal(f.admission.task, f.task);
        assert.equal(f.taskSignal.aborted, false);
      } finally {
        await f.admission.close();
      }
    },
  );
}

test(
  "caller cancellation covers Scope acquisition without cancelling another waiter",
  { timeout: 3000 },
  async () => {
    const f = fixture("ready");
    const controller = new AbortController();
    const first = f.admission.prepare(controller.signal);
    const second = f.admission.prepare();
    try {
      assert(f.taskSignal);
      controller.abort(new Error("cancelled during scope"));
      await assert.rejects(first, /cancelled during scope/);
      assert.equal(f.taskSignal.aborted, false);
      f.opened.resolve(f.task);
      await second;
      assert.equal(f.admission.task, f.task);
    } finally {
      await f.admission.close();
    }
  },
);

test(
  "closing admission cancels every waiter and its shared Scope operation",
  { timeout: 3000 },
  async () => {
    const f = fixture("ready");
    const first = f.admission.prepare();
    const second = f.admission.prepare();
    const settled = Promise.allSettled([first, second]);
    f.taskSignal.addEventListener(
      "abort",
      () => f.opened.reject(f.taskSignal.reason),
      { once: true },
    );
    await f.admission.close();
    assert.equal(f.taskSignal.aborted, true);
    assert((await settled).every((result) => result.status === "rejected"));
  },
);

test("an attachment timeout is paid once and cancellation keeps its native reason", async () => {
  const { instance } = fixture();
  const admit = () => new Admission(instance, { events: ["tool.before"], timeoutMs: 100 });
  const first = admit();
  assert.equal(await first.prepareAttached(), undefined);
  const next = admit();
  assert.equal(await next.prepareAttached(), undefined);
  assert.equal(next.preparing, undefined);
  const reason = Error("native cancellation");
  await assert.rejects(next.prepareAttached(AbortSignal.abort(reason)), error => error === reason);
  await first.closeAttached();
  await next.closeAttached();
});

test("optional input fallback leaves subsequent discovery to the controller", async () => {
  const { instance, opened, task } = fixture();
  instance.options.availability = "native_fallback";
  instance.options.capabilities.events["input.submit"] = [];
  const admit = () => new Admission(instance, { events: ["input.submit"], timeoutMs: 100 });
  const first = admit(), next = admit();
  opened.resolve({ ...task, fallback: true, _activeScope: () => false });
  try {
    assert.equal(await first.prepareAttached(), undefined);
    assert.equal(first.fallback, true);
    assert.equal(await next.prepareAttached(), undefined);
    assert.equal(next.preparing, undefined);
    instance.state = "ready";
    assert.equal(await next.prepareAttached(), undefined);
    assert.equal(next.task, undefined);
  } finally {
    await Promise.all([first.closeAttached(), next.closeAttached()]);
  }
});

test("deployment errors degrade a side attachment without masking transport loss", async t => {
  const reports = t.mock.method(diagnostics, "write", () => true);
  for (const error of [
    new AwError("sdk_protocol_version"),
    new AwError("sdk_not_ready"),
    new AwError("ETIMEDOUT"),
    Object.assign(new Error("provider preparation failed"), { unavailable: true }),
  ]) {
    const { admission, instance, opened } = fixture("ready");
    const waiting = admission.prepareAttached();
    opened.reject(error);
    // Native work continues under unknown policy; the cause stays distinct.
    assert.equal(await waiting, undefined);
    assert.equal(admission.diagnostic, error);
    assert(!instance.attachmentUnavailable);
    await admission.closeAttached();
  }
  const causes = reports.mock.calls.map(call => String(call.arguments[0]));
  assert.deepEqual(causes, ["sdk_protocol_version", "sdk_not_ready", "ETIMEDOUT", "attachment_failed"]
    .map(code => `AW attachment degraded; cause=${code}\n`));
  for (const error of [new DOMException("unrelated cancellation", "AbortError")]) {
    const { admission, opened } = fixture("ready");
    const waiting = admission.prepareAttached();
    opened.reject(error);
    await assert.rejects(waiting, value => value === error);
    await admission.closeAttached();
  }
  const { admission, instance, opened } = fixture("ready");
  const waiting = admission.prepareAttached();
  opened.reject(new AwError("ECONNRESET", { transport: true }));
  assert.equal(await waiting, undefined);
  assert.equal(admission.diagnostic, undefined);
  assert.equal(instance.attachmentUnavailable, true);
  await admission.closeAttached();
});

test("background deployment errors supersede an earlier outage and are reported once", async t => {
  const reports = t.mock.method(diagnostics, "write", () => true);
  const { instance } = fixture();
  instance.attachmentUnavailable = true;
  const error = instance.lastError = new AwError("sdk_protocol_version");
  for (let i = 0; i < 2; i++) {
    const scope = new TaskScope(instance, { timeoutMs: 100 });
    await assert.rejects(scope.open(".", {}, { attached: true }), { code: "attachment_unavailable" });
    assert.equal(scope.admission.diagnostic, error);
    await scope.admission.closeAttached();
  }
  assert.deepEqual(reports.mock.calls.map(call => call.arguments[0]),
    ["AW attachment degraded; cause=sdk_protocol_version\n"]);
  instance.closed = true;
  const closed = new Admission(instance, { events: ["tool.before"], timeoutMs: 100 });
  await assert.rejects(closed.prepareAttached(), { code: "instance_closed" });
});
