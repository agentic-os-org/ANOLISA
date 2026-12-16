/** Hold an AW Task from the native pre-step gate through committed turn/end. */
export function installNativeTurns(ctx, runTask) {
  const turns = new Map();
  let drained;

  async function run(record, signal) {
    try {
      const cwd = await ctx.workingDirectory.ensure(record.agent, signal);
      signal.throwIfAborted();
      await runTask(record.session.id, () => {
        signal.throwIfAborted();
        // Enter the native loop only after runTask has installed its callbacks.
        record.end = Promise.withResolvers();
        record.ready.resolve();
        return record.end.promise;
      }, { signal, cwd });
    } catch (error) {
      // Preserve native pre-step and turn failures at their original boundary.
      if (record.end) {
        // A committed cancellation ends this turn and permits the next admission.
        if (signal.aborted && error === signal.reason) return;
        throw error;
      }
      record.ready.reject(error);
    }
  }

  function finish(record) {
    if (!record.closing) {
      if (record.end) record.end.resolve();
      else record.controller.abort();
      record.closing = record.done.then(() => turns.delete(record.session.id));
      record.closing.catch(() => {
        process.stderr.write("AW DeepSeek turn release failed\n");
      });
    }
    return record.closing;
  }

  async function preStep({ agent, turn, step, signal }, next) {
    const { session } = agent;
    if (!session || session.id !== agent.id || !Number.isSafeInteger(turn) || turn < 1)
      throw Error("Invalid DeepSeek turn identity");
    let record = turns.get(session.id);
    if (record?.closing) {
      await record.closing;
      record = turns.get(session.id);
    }
    if (drained) throw Error("DeepSeek turn plugin is closed");
    signal.throwIfAborted();
    if (record && (record.agent !== agent || record.session !== session || record.turn !== turn))
      throw Error("DeepSeek session still owns another turn");
    if (!record) {
      if (step !== 1) throw Error("DeepSeek turn started before admission");
      const controller = new AbortController();
      const lifetime = AbortSignal.any([signal, controller.signal]);
      record = { agent, session, turn, controller, ready: Promise.withResolvers() };
      turns.set(session.id, record);
      record.done = run(record, lifetime);
    }
    await record.ready.promise;
    signal.throwIfAborted();
    record.controller.signal.throwIfAborted();
    if (record.closing) throw Error("DeepSeek turn has ended");
    return next();
  }

  const subscriptions = [
    ctx.on("agent/pre-step", preStep, { prepend: true }),
    ctx.on("session/event", (session, event) => {
      if (event.type !== "turn/end") return;
      const record = turns.get(session.id);
      if (record?.session === session && record.turn === event.data.turn) finish(record);
    }),
    ctx.on("agent/disposed", ({ agent }) => {
      const record = turns.get(agent.id);
      if (record?.agent === agent) {
        record.controller.abort();
        finish(record);
      }
    }),
  ];

  async function drain() {
    for (const unsubscribe of subscriptions) unsubscribe();
    const results = await Promise.allSettled(Array.from(turns.values(), record => {
      record.controller.abort();
      return finish(record);
    }));
    const errors = results.filter(result => result.status === "rejected").map(result => result.reason);
    if (errors.length) throw new AggregateError(errors, "DeepSeek turn release failed");
  }

  return () => drained ??= drain();
}
