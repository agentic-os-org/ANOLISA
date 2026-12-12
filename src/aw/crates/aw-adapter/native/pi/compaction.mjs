/** Observe Pi's selected history and confirmed session revisions. */
import { randomUUID } from "node:crypto";

function selectedContext(event) {
  try {
    const { messagesToSummarize: history, turnPrefixMessages: prefix } = event.preparation;
    if (!Array.isArray(history) || !Array.isArray(prefix)) return;
    const count = history.length + prefix.length;
    if (!count || count > 4096) return;
    // Snapshot both parts before the first observer yields. Never substitute
    // branchEntries, which also contains history outside the selected span.
    const encoded = JSON.stringify({ scope: "selected", messages: [...history, ...prefix] });
    if (Buffer.byteLength(encoded) > 256 * 1024) return;
    const context = JSON.parse(encoded);
    if (context.messages.every(message =>
        message !== null && typeof message === "object" && !Array.isArray(message)))
      return context;
  } catch {
    // Extensions may supply cyclic or otherwise non-JSON values. The attempt
    // still has metadata, and native compaction keeps its original inputs.
  }
}

// Pi 1.3.0 finds the first entry with the same summary for session_compact.
// Use the new child of the previous leaf and check its projection instead.
function checkpoint(manager, event, fields) {
  try {
    return {
      manager, reason: event.reason, signal: event.signal,
      session_id: fields.session_id, compaction: fields.compaction,
      leaf: manager.getLeafId(), count: manager.getEntryCount(),
    };
  } catch {
    // Missing bookkeeping must not interrupt native compaction.
  }
}

function committed(manager, event, attempt) {
  try {
    if (attempt.manager !== manager || attempt.session_id !== manager.getSessionId() ||
        attempt.signal?.aborted || attempt.reason !== event.reason ||
        manager.getEntryCount() !== attempt.count + 1) return;
    const leaf = manager.getLeafEntry();
    if (leaf?.type !== "compaction" || !leaf.id || leaf.parentId !== attempt.leaf ||
        leaf.summary !== event.compactionEntry?.summary) return;
    const projected = manager.buildSessionProjection().entries[0];
    if (projected.sourceEntry.id !== leaf.id ||
        !projected.messages.some(message => message.role === "compactionSummary" && message.summary === leaf.summary)) return;
    return {
      session_id: attempt.session_id,
      compaction: { ...attempt.compaction, context_revision: leaf.id },
    };
  } catch {
    // An unavailable projection leaves the outcome unknown.
  }
}

export function observeCompaction(session, lifecycle, observe) {
  const before = lifecycle["compact.before"];
  const after = lifecycle["compact.after"].length > 0;
  if (!before.length && !after) return;
  const runner = session.extensionRunner;
  const includeContext = before.some(hook => hook.include_compaction_context === true);
  const { hasHandlers, emit } = runner;
  // Pi skips dispatch when no extension subscribes. Preserve native
  // cancellation and custom summaries by returning the exact handler result.
  const handles = type => type === "session_before_compact" ||
    (after && type === "session_compact_failed") || hasHandlers.call(runner, type);
  let pending;
  let active = 0;
  const dispatch = async (event, ...args) => {
    if (event.type === "session_before_compact") {
      const trigger = event.reason === "manual" ? "manual"
        : ["threshold", "overflow"].includes(event.reason) ? "automatic" : "unknown";
      const fields = {
        session_id: session.sessionManager.getSessionId(),
        compaction: { id: randomUUID(), trigger },
      };
      if (after) {
        // The native completion has no attempt token. Overlap invalidates both.
        active++;
        pending = active === 1 ? checkpoint(session.sessionManager, event, fields) : undefined;
      }
      if (includeContext) {
        const context = selectedContext(event);
        if (context) fields.compaction_context = context;
      }
      if (before.length) await observe("compact.before", fields);
    } else if (after && active &&
               (event.type === "session_compact" || event.type === "session_compact_failed")) {
      const attempt = pending;
      pending = undefined;
      active--;
      if (attempt && event.type === "session_compact") {
        const fields = committed(session.sessionManager, event, attempt);
        if (fields) await observe("compact.after", fields);
      }
    }
    return emit.call(runner, event, ...args);
  };
  runner.hasHandlers = handles;
  runner.emit = dispatch;
  return () => {
    if (runner.hasHandlers === handles) runner.hasHandlers = hasHandlers;
    if (runner.emit === dispatch) runner.emit = emit;
  };
}
