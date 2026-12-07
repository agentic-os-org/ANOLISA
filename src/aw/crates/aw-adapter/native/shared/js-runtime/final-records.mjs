/** Publish the identity snapshot, with a revocable lifetime for enforcing gates. */
import { closeSync, fstatSync, openSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import { isDeepStrictEqual } from 'node:util';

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
      let fd, normalized;
      try {
        const serialized = JSON.stringify(records);
        normalized = JSON.parse(serialized);
        // Only additions can keep the previous generation live until rename.
        if (published && !Object.entries(published).every(([key, value]) =>
          Object.hasOwn(normalized, key) && isDeepStrictEqual(normalized[key], value))) revoke();
        fd = openSync(temporary, 'w', 0o600);
        writeFileSync(fd, `{"pid":${process.pid},"fd":${fd},"records":${serialized}}`);
        renameSync(temporary, `${path}.json`);
      } catch (error) {
        if (fd !== undefined) {
          try { closeSync(fd); } catch { /* Preserve the publication error. */ }
        }
        try { revoke(); } catch { /* Preserve the publication error. */ }
        try { unlinkSync(temporary); } catch { /* Cleanup is best effort. */ }
        throw error;
      }
      const previous = current;
      current = fd;
      published = normalized;
      if (previous !== undefined) closeSync(previous);
      return true;
    },
  };
}

const sameFile = (a, b) => a.ino === b.ino && a.dev === b.dev;

export function readFinalRecords(root, name, enforce, { signal, maxAttempts = 8, deadlineMs = 50 } = {}) {
  signal?.throwIfAborted();
  const path = `${root}/${name}-final-records.json`;
  if (!enforce) return JSON.parse(readFileSync(path, 'utf8'));
  const deadline = performance.now() + deadlineMs;
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    if (attempt > 0) {
      signal?.throwIfAborted();
      if (performance.now() >= deadline) break;
    }
    let snapshot;
    try {
      snapshot = openSync(path, 'r');
      const { pid, fd, records } = JSON.parse(readFileSync(snapshot, 'utf8'));
      if (!Number.isInteger(pid) || pid <= 0 || !Number.isInteger(fd) || fd < 0 ||
          (pid === process.pid && fd === snapshot) ||
          !records || typeof records !== 'object' || Array.isArray(records)) return {};
      const actual = fstatSync(snapshot, { bigint: true });
      try {
        if (sameFile(actual, statSync(`/proc/${pid}/fd/${fd}`, { bigint: true }))) return records;
      } catch { /* The writer no longer proves this snapshot is live. */ }
      // An unchanged pathname indicates revocation. Only a replaced pathname
      // can justify another read, which must validate its own descriptor.
      if (sameFile(actual, statSync(path, { bigint: true }))) return {};
    } catch {
      return {};
    } finally {
      if (snapshot !== undefined) closeSync(snapshot);
    }
  }
  return {};
}
