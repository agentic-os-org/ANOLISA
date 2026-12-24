/** Callable guards and live forwarding for runtime-resolved profile exports. */
import { createHash } from "node:crypto";
import { AwError } from "./transport.mjs";

const NATIVE_CODE = /\{\s*\[native code\]\s*\}$/;
export const guards = new WeakMap();

export function functionCodeSha256(fn) {
  const source = Function.prototype.toString
    .call(guards.get(fn)?.native ?? fn)
    .replaceAll("\r\n", "\n")
    .trim();
  if (NATIVE_CODE.test(source))
    throw new AwError("source_probe_fingerprint_mismatch");
  return createHash("sha256").update(source).digest("hex");
}

export function verifyFingerprint(target, fn) {
  if (target.code_sha256 && functionCodeSha256(fn) !== target.code_sha256)
    throw new AwError("source_probe_fingerprint_mismatch");
}

// A bound guard still dispatches through the original receiver and arguments.
// Save the corresponding native binding for ordinary method assignment/restore.
export function bindGuard(receiver, ...args) {
  const fn = Function.prototype.bind.call(this, receiver, ...args);
  const guard = guards.get(this);
  if (!guard?.target) return fn;
  const previous = guard.binding;
  const original =
    previous?.original ?? (guard.live ? guard.live() : guard.native);
  const parameters = previous
    ? [...previous.parameters, ...args]
    : [receiver, ...args];
  const bound = callableProxy(fn, () => fn);
  guards.set(bound, {
    target: guard.target,
    native: Function.prototype.bind.call(
      previous ? guard.native : original,
      receiver,
      ...args,
    ),
    binding: { original, parameters },
  });
  return bound;
}

// A live export may change which keys exist. Its proxy must remain extensible,
// and descriptors on that proxy must allow replacement with the next export.
function liveProperties(current) {
  return {
    has: (_, key) => Reflect.has(current(), key),
    ownKeys: () => Reflect.ownKeys(current()),
    getPrototypeOf: () => Reflect.getPrototypeOf(current()),
    getOwnPropertyDescriptor(_, key) {
      const descriptor = Reflect.getOwnPropertyDescriptor(current(), key);
      return descriptor && { ...descriptor, configurable: true };
    },
    defineProperty(_, key, descriptor) {
      return (
        descriptor.configurable !== false &&
        Reflect.defineProperty(current(), key, descriptor)
      );
    },
    deleteProperty: (_, key) => Reflect.deleteProperty(current(), key),
    setPrototypeOf: (_, prototype) =>
      Reflect.setPrototypeOf(current(), prototype),
    preventExtensions: () => false,
  };
}

// [[Construct]] is set at proxy creation. Probe it without invoking SDK code
// or reading its prototype (which may itself be an accessor).
function callableShell(fn) {
  try {
    new new Proxy(fn, { construct: () => ({}) })();
    return function () {}.bind(null);
  } catch {
    return () => {};
  }
}

function callableProxy(
  proxyTarget,
  getCurrent,
  call = (receiver, args, newTarget) =>
    newTarget
      ? Reflect.construct(getCurrent(), args, newTarget)
      : Reflect.apply(getCurrent(), receiver, args),
) {
  const virtual = proxyTarget !== getCurrent();
  const methods = new WeakMap();
  const nativeReceiver = (receiver) =>
    receiver === forward ? getCurrent() : receiver;
  const methodHandler = {
    apply(fn, receiver, args) {
      return Reflect.apply(fn, nativeReceiver(receiver), args);
    },
  };
  const forward = new Proxy(proxyTarget, {
    ...(virtual ? liveProperties(getCurrent) : {}),
    get(_fn, property, receiver) {
      const value = Reflect.get(
        getCurrent(),
        property,
        nativeReceiver(receiver),
      );
      if (typeof value !== "function") return value;
      const own = Object.getOwnPropertyDescriptor(proxyTarget, property);
      if (own && !own.configurable && own.writable === false) return own.value;
      if (value === Function.prototype.bind && guards.get(receiver)?.target)
        return bindGuard;
      // Function invocation helpers must still enter this proxy's apply trap.
      if (
        value === Function.prototype.call ||
        value === Function.prototype.apply ||
        value === Function.prototype.bind
      )
        return value;
      // Ordinary method calls need the native class for private static fields.
      // An extracted method still takes its receiver from the caller.
      if (!methods.has(value))
        methods.set(value, new Proxy(value, methodHandler));
      return methods.get(value);
    },
    set(_fn, property, value, receiver) {
      return Reflect.set(
        getCurrent(),
        property,
        value,
        nativeReceiver(receiver),
      );
    },
    apply(_fn, receiver, args) {
      return call(receiver, args);
    },
    construct(_fn, args, newTarget) {
      return call(undefined, args, nativeReceiver(newTarget));
    },
  });
  return forward;
}

export function wrap(fn, target, invoke, live) {
  const getCurrent = live ?? (() => fn);
  // A proxy over the native function must return a locked own method verbatim.
  const virtual =
    live ||
    Reflect.ownKeys(fn).some((key) => {
      const property = Object.getOwnPropertyDescriptor(fn, key);
      return (
        property?.configurable === false &&
        property.writable === false &&
        typeof property.value === "function"
      );
    });
  const wrapped = callableProxy(
    virtual ? callableShell(fn) : fn,
    getCurrent,
    (receiver, args, newTarget) =>
      invoke(target, fn, receiver, args, getCurrent, newTarget),
  );
  guards.set(wrapped, { native: fn, target, live });
  return wrapped;
}

export function guardProperty(value, target, invoke, replacing) {
  if (typeof value !== "function")
    throw new AwError("source_verify_target_missing");
  const guard = guards.get(value);
  if (guard?.target === target) return value;
  if (guard && !guard.binding)
    throw new AwError("source_verify_duplicate_binding");
  if (
    !guard &&
    replacing &&
    NATIVE_CODE.test(Function.prototype.toString.call(value))
  )
    throw new AwError("source_verify_opaque_replacement");

  // Bind the destination guard so admission sees the effective receiver and args.
  const binding = guard?.binding;
  const original = binding?.original ?? value;
  verifyFingerprint(target, original);
  const wrapped = wrap(original, target, invoke);
  return binding
    ? Reflect.apply(bindGuard, wrapped, binding.parameters)
    : wrapped;
}

export function forwardExport(namespace, key) {
  // A restored live binding can later become a constructor.
  return callableProxy(function () {}.bind(null), () => namespace[key]);
}

export function iteratorOf(value, async) {
  const acquire = async
    ? (value?.[Symbol.asyncIterator] ?? value?.[Symbol.iterator])
    : value?.[Symbol.iterator];
  const iterator = acquire ? acquire.call(value) : value;
  if (typeof iterator?.next !== "function")
    throw new AwError("source_callable_required");
  return iterator;
}

export function iteratorStep(iterator, method, args) {
  if (typeof iterator[method] === "function")
    return Reflect.apply(iterator[method], iterator, args);
  if (method === "return") return { done: true, value: args[0] };
  throw args[0];
}

export function profileIterator(async, run) {
  return {
    [async ? Symbol.asyncIterator : Symbol.iterator]() {
      return this;
    },
    next(...args) {
      return run("next", args);
    },
    return(...args) {
      return run("return", args);
    },
    throw(...args) {
      return run("throw", args);
    },
  };
}

// Retain call-time context, but admit async iterators only when first read.
export function lazyAsyncIterator(start) {
  let iterator;
  async function step(method, args) {
    const open = start;
    start = undefined;
    if (open && method === "next") iterator = iteratorOf(await open(), true);
    if (!iterator && method === "next") return { value: undefined, done: true };
    return iteratorStep(iterator ?? {}, method, args);
  }
  let pending;
  return profileIterator(true, (method, args) => {
    // The first read must enter admission before a same-turn teardown.
    const result = pending
      ? pending.then(() => step(method, args))
      : step(method, args);
    pending = result.catch(() => {});
    return result;
  });
}
