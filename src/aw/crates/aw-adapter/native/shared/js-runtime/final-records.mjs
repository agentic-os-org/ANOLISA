/** Publish the identity snapshot, with a revocable lifetime for enforcing gates. */
import { closeSync, fstatSync, openSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import fs from 'node:fs/promises';

export function finalRecords(root, name, enforce) {
  const path = `${root}/${name}-final-records`;
  let current;
  let published;
  let closed = false;
  const revoke = () => {
    published = undefined;
    if (current === undefined) return;
    const fd = current;
    current = undefined;
    closeSync(fd);
  };
  return {
    close() { closed = true; revoke(); },
    publish(records) {
      if (closed) throw Error('AW final identity snapshot is closed');
      const temporary = `${path}.tmp`;
      if (!enforce) {
        try {
          writeFileSync(temporary, JSON.stringify(records), { mode: 0o600 });
          renameSync(temporary, `${path}.json`);
          return true;
        } catch {
          return false;
        }
      }
      let fd, entries;
      try {
        const serialized = JSON.stringify(records);
        // Compare the values readers receive without a recursive object walk.
        entries = new Map(Object.entries(JSON.parse(serialized))
          .map(([key, value]) => [key, JSON.stringify(value)]));
        // Only additions can keep the previous generation live until rename.
        if (published && ![...published].every(([key, value]) => entries.get(key) === value)) revoke();
        fd = openSync(temporary, 'w', 0o600);
        writeFileSync(fd, `{"pid":${process.pid},"fd":${fd},"records":${serialized}}`);
        renameSync(temporary, `${path}.json`);
      } catch (error) {
        try { revoke(); } catch { /* Preserve the publication error. */ }
        if (fd !== undefined) {
          try { closeSync(fd); } catch { /* Preserve the publication error. */ }
        }
        try { unlinkSync(temporary); } catch { /* Cleanup is best effort. */ }
        throw error;
      }
      const previous = current;
      current = fd;
      published = entries;
      if (previous !== undefined) closeSync(previous);
      return true;
    },
  };
}

const sameFile = (a, b) => a.ino === b.ino && a.dev === b.dev;

async function readSnapshot(path, signal) {
  let snapshot;
  try {
    snapshot = await fs.open(path, 'r');
    signal?.throwIfAborted();
    // Validate the opened descriptor without extra threadpool hops so
    // concurrent publications cannot overtake /proc validation on busy hosts.
    const { pid, fd, records } = JSON.parse(readFileSync(snapshot.fd, 'utf8'));
    if (!Number.isInteger(pid) || pid <= 0 || !Number.isInteger(fd) || fd < 0 ||
        (pid === process.pid && fd === snapshot.fd) ||
        !records || typeof records !== 'object' || Array.isArray(records)) return {};
    const actual = fstatSync(snapshot.fd, { bigint: true });
    let live;
    try { live = statSync(`/proc/${pid}/fd/${fd}`, { bigint: true }); } catch { /* Revoked or replaced. */ }
    signal?.throwIfAborted();
    if (live && sameFile(actual, live)) return { records };
    // An unchanged pathname indicates revocation. A replacement must prove
    // its own descriptor is live before any records can be returned.
    return { replaced: !sameFile(actual, statSync(path, { bigint: true })) };
  } catch {
    return {};
  } finally {
    // Do not yield to filesystem I/O after the final liveness check.
    if (snapshot) void snapshot.close().catch(() => {});
  }
}

async function reopenBefore(path, signal, deadline) {
  const retry = new AbortController();
  const retrySignal = signal ? AbortSignal.any([signal, retry.signal]) : retry.signal;
  let timer;
  const expired = new Promise(resolve => {
    timer = setTimeout(() => {
      retry.abort();
      resolve(undefined);
    }, Math.ceil(deadline - performance.now()));
  });
  try {
    return await Promise.race([expired, readSnapshot(path, retrySignal)]);
  } finally {
    clearTimeout(timer);
  }
}

async function readEnforcing(path, signal, budget) {
  let deadline;
  try {
    for (;;) {
      const snapshot = deadline === undefined
        ? await readSnapshot(path, signal)
        : await reopenBefore(path, signal, deadline);
      signal?.throwIfAborted();
      if (snapshot === undefined) {
        budget.remainingMs = 0;
        return {};
      }
      if (deadline !== undefined && performance.now() >= deadline) return {};
      const { records, replaced } = snapshot;
      if (!replaced) return records ?? {};
      deadline ??= performance.now() + budget.remainingMs;
      if (budget.remainingRetries <= 0 || performance.now() >= deadline) return {};
      budget.remainingRetries--;
    }
  } finally {
    // Only reopens spend retry time. The request can always try a fresh read
    // after a Provider call, even if previous reopens spent the budget.
    if (deadline !== undefined)
      budget.remainingMs = Math.max(0, Math.min(budget.remainingMs, deadline - performance.now()));
  }
}

export async function readFinalRecords(root, name, enforce, {
  signal, budget = {}, maxAttempts, deadlineMs = 50,
} = {}) {
  signal?.throwIfAborted();
  const path = `${root}/${name}-final-records.json`;
  if (!enforce) return JSON.parse(await fs.readFile(path, { encoding: 'utf8', signal }));
  if (maxAttempts <= 0) return {};
  budget.remainingRetries ??= maxAttempts === undefined ? 8 : maxAttempts - 1;
  budget.remainingMs ??= deadlineMs;
  if (!signal) return readEnforcing(path, signal, budget);

  // An in-flight open cannot be cancelled by Node. Stop waiting for it on
  // abort and let readSnapshot close any handle when that operation settles.
  let abort;
  const cancelled = new Promise((_, reject) => {
    abort = () => reject(signal.reason);
    signal.addEventListener('abort', abort, { once: true });
  });
  try {
    return await Promise.race([cancelled, readEnforcing(path, signal, budget)]);
  } finally {
    signal.removeEventListener('abort', abort);
  }
}
