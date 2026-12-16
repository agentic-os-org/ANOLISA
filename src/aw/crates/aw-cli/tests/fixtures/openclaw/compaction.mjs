/** Exercise the pinned embedded client's selection without an upstream model. */
import assert from 'node:assert/strict';

export async function exerciseCompaction(dist) {
  // Loading the coordinator exercises its digest and injection anchor. Simulate
  // its retry handoff here so the client can use an in-memory transcript.
  await import(new URL('compact-lmmQAHsq.mjs', dist));
  const { n: AgentSession } = await import(new URL('resource-loader-v8341X6T.mjs', dist));
  const observer = globalThis[Symbol.for('aw.openclaw.compact')];
  const history = Array.from({ length: 6 }, (_, index) => ({
    type: 'message', id: String(index), parentId: index ? String(index - 1) : null,
    timestamp: new Date().toISOString(),
    message: { role: index % 2 ? 'assistant' : 'user', content: [{ type: 'text', text: 'private '.repeat(100) }],
      timestamp: Date.now() },
  }));
  let selections = 0;
  const run = async (owner, entries, trigger, runId) => {
    const session = {
      model: {}, agent: {}, getCompactionRequestAuth: async () => ({}),
      sessionManager: { getBranch: () => entries },
      currentExtensionRunner: {
        hasHandlers: () => true,
        async emit(event) {
          assert.equal(event.type, 'session_before_compact');
          assert.ok(event.preparation.messagesToSummarize.length);
          selections++;
          return { cancel: true };
        },
      },
    };
    observer.bindClient(session, owner, 'fixture-session', trigger, runId);
    return AgentSession.prototype.runCompactionWork.call(session, {
      mode: 'manual', settings: { enabled: true, reserveTokens: 1024, keepRecentTokens: 16 },
      signal: new AbortController().signal,
    });
  };
  await assert.rejects(run({}, [], 'manual'), /Nothing to compact/);
  const request = {};
  for (const [owner, trigger, runId] of [
    [request, 'budget', 'fixture-turn'],
    [request, 'budget', 'fixture-turn'],
    [{}, 'manual', 'outside-turn'],
    [{}, 'overflow', undefined],
  ]) {
    const outcome = await run(owner, history, trigger, runId);
    assert.equal(outcome.status, 'aborted');
  }
  assert.equal(selections, 4);
  return selections;
}
