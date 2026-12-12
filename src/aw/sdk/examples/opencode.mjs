/** Copy as .opencode/plugins/aw.js alongside an installed @anolisa/aw-sdk. */
import { LanguageSource } from "@anolisa/aw-sdk/sources";

// Each call may consume two of the Service's 256 observation slots, which
// also keeps this scope below the 1024 non-ledger Hook event limit.
const MAX_SHARED_CALLS = 128;

// One run can issue several model requests and concurrent tool calls. OpenCode
// resolves wait at idle, including follow-up work, or rejects it on failure.
function sessionRuns(ctx, source, shutdown) {
  const runs = new Map();

  async function retire(sessionID, run) {
    try {
      await ctx.session.wait({ sessionID }, { signal: shutdown });
    } catch {
      if (!shutdown.aborted) console.error("OpenCode session wait failed. Retiring the AW scope.");
    }
    // Stop sharing immediately, then let already admitted calls finish.
    runs.delete(sessionID);
    if (!run.active) await run.session.close();
  }

  return async ({ sessionID, id, signal }, callback) => {
    if (!ctx.session?.wait) return source.withSession({ sessionId: sessionID }, callback);
    let run = runs.get(sessionID);
    if (run) {
      run.active++;
    } else {
      run = { session: source.session({ sessionId: sessionID }), calls: new Set(), active: 1 };
      runs.set(sessionID, run);
      retire(sessionID, run).catch(() => console.error("AW session release failed"));
    }
    try {
      await run.session.prepare(signal);
      if (run.session.task.routes.hooks.length) {
        // OpenCode can reuse a call ID in another message. Keep the run's
        // policy pinned and isolate the call before dispatching any event.
        if (run.calls.size >= MAX_SHARED_CALLS || run.calls.has(id))
          return await source.withSession({ sessionId: sessionID }, callback);
        run.calls.add(id);
      }
      return await callback(run.session);
    } finally {
      run.active--;
      if (!run.active && runs.get(sessionID) !== run) await run.session.close();
    }
  };
}

export default {
  id: "aw-tools",
  async setup(ctx) {
    const endpoint = process.env.AW_SOCKET;
    const source = LanguageSource.create({
      endpoint,
      target: "app",
      events: ["tool.before", "tool.after"],
      availability: "required",
      reloadable: true,
      cwd: ctx.location.directory,
      environment: {},
    });
    const shutdown = new AbortController();
    const withRun = sessionRuns(ctx, source, shutdown.signal);
    function checkedTool(name, execute) {
      return async (input, call) => {
        // A setup error can cause OpenCode to skip the plugin entirely.
        if (!endpoint) throw new Error("AW_SOCKET is required");
        if (!call.sessionID || !call.id) throw new Error("Missing OpenCode tool identity");
        call.signal.throwIfAborted();
        await source.connect();
        return withRun(call, (session) => {
          const checked = session.wrapTool((args) => execute(args, call), {
            name,
            extractCallId: () => call.id,
            extractSignal: () => call.signal,
            extractResult: (result) => result.content ?? null,
          });
          return checked(input);
        });
      };
    }
    await ctx.tool.transform((editor) => {
      for (const name of ["read", "write", "shell"]) {
        editor.update(name, (tool) => {
          tool.execute = checkedTool(name, tool.execute);
        });
      }
    });
    return () => {
      shutdown.abort();
      return source.close();
    };
  },
};
