/** Only the approved worker imports this view of node:async_hooks. */
import hooks from "node:async_hooks";
export * from "node:async_hooks";

let lookup, selected;
export function configure(resolve) {
  if (lookup) throw new Error("AW Qoder session dispatch already installed");
  lookup = resolve;
}

export class AsyncLocalStorage extends hooks.AsyncLocalStorage {
  run(id, operation, ...args) {
    if (selected && selected !== this) return super.run(id, operation, ...args);
    const run = lookup(id);
    // Before the first admitted dispatch other stores can also carry strings.
    if (!selected && !run) return super.run(id, operation, ...args);
    if (!run) return Promise.reject(new Error("AW Qoder session dispatch unavailable"));
    selected = this;
    return super.run(id, () => run(() => operation(...args)));
  }
}

export default { ...hooks, AsyncLocalStorage };
