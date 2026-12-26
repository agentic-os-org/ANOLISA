/** Publish a dispatch only while its JavaScript continuation owns the thread. */
import { createHook } from "node:async_hooks";
import { types } from "node:util";
import { AwError } from "./transport.mjs";

// A thread has one slot. Competing hooks must never restore each other's markers.
let owner;

export class AsyncPublication {
  #leases = new Map();
  #current = null;
  #frames = [];
  #pending = 0;
  #failed = false;
  #publish;
  #hook = createHook({
    // Node can call before() ahead of the AsyncLocalStorage context switch.
    // Use the ID because Node can reuse the resource object.
    init: (id) => {
      if (this.#current) this.#leases.set(id, this.#current);
    },
    destroy: (id) => { this.#leases.delete(id); },
    before: (id) => {
      const lease = this.#leases.get(id);
      // A resource can re-enter with the same ID while its outer frame is clear.
      if (!this.#frames.length && !this.#current && !lease?.active) return;
      this.#frames.push({ id, previous: this.#current });
      // An exception escaping an async_hooks callback terminates the process.
      try {
        this.#switch(lease?.active ? lease : null);
      } catch {
        this.#retire();
      }
    },
    after: (id) => {
      if (this.#frames.at(-1)?.id !== id) return;
      const { previous } = this.#frames.pop();
      try {
        this.#switch(previous?.active ? previous : null);
      } catch {
        this.#retire();
      }
    },
  });

  constructor(publish) {
    this.#publish = publish;
  }

  get busy() {
    return this.#pending !== 0;
  }

  #write(value) {
    const result = this.#publish(value);
    if (result === true) return;
    if (types.isPromise(result)) Promise.prototype.then.call(result, undefined, () => {});
    throw new AwError("tid_carrier_publication_failed");
  }

  #switch(next) {
    if (this.#failed) return;
    // Admission loss is local to one dispatch. It must not poison sibling calls.
    if (next && (!next.active || !next.live())) {
      next.active = false;
      next = null;
    }
    if (this.#current === next) return;
    this.#write(next?.marker ?? null);
    this.#current = next;
  }

  #retire() {
    this.#failed = true;
    // A failed write must preserve the previous value, which we still own.
    if (this.#current) {
      try { this.#write(null); } catch { /* The caller must retire this thread. */ }
      this.#current = null;
    }
  }

  #check(lease) {
    if (this.#failed) throw new AwError("tid_carrier_publication_failed");
    if (lease?.active && !lease.live()) lease.active = false;
    if (!lease?.active) throw new AwError("tid_carrier_session_unacknowledged");
  }

  #invoke(lease, operation) {
    this.#check(lease);
    const previous = this.#current;
    this.#switch(lease);
    try {
      if (this.#current !== lease) throw new AwError("tid_carrier_session_unacknowledged");
      return operation();
    } finally {
      // Never keep the thread marked over an await, even on synchronous throw.
      try { this.#switch(previous); } catch { this.#retire(); }
    }
  }

  bind(callback) {
    const lease = this.#current;
    this.#check(lease);
    // A shared emitter invokes listeners synchronously in the sender's context.
    // Switch the thread explicitly before any user code can run.
    const publication = this;
    return function (...args) {
      return publication.#invoke(lease, () => Reflect.apply(callback, this, args));
    };
  }

  async run(marker, live, operation) {
    if (this.#failed) throw new AwError("tid_carrier_publication_failed");
    if (owner && owner !== this) throw new AwError("tid_carrier_slot_collision");
    if (this.#pending === 0) {
      owner = this;
      this.#hook.enable();
    }
    this.#pending++;
    const lease = { marker, live, active: true };
    try {
      let result;
      try {
        result = this.#invoke(lease, operation);
        if (types.isPromise(result)) result = await result;
      } catch (cause) {
        // The host needs to retire the worker even if the tool also failed.
        if (this.#failed) throw new AwError("tid_carrier_publication_failed", { cause });
        throw cause;
      }
      if (this.#failed) throw new AwError("tid_carrier_publication_failed");
      if (!lease.active || !live()) throw new AwError("tid_carrier_session_unacknowledged");
      if (typeof result?.then === "function" || typeof result?.next === "function" ||
          typeof result?.[Symbol.asyncIterator] === "function")
        throw new AwError("tid_carrier_unsupported_tool");
      return result;
    } finally {
      // Timers and other detached resources can retain this store indefinitely.
      lease.active = false;
      lease.marker = lease.live = undefined;
      if (!--this.#pending) {
        this.#hook.disable();
        this.#leases.clear();
        this.#frames.length = 0;
        owner = undefined;
      }
    }
  }
}
