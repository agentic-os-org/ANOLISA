/** Local descriptors, package resolution, and module loader bindings for ProfileSource. */
import { randomUUID } from "node:crypto";
import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { Session as Inspector } from "node:inspector";
import Module, { createRequire, register } from "node:module";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { once } from "node:events";
import { types } from "node:util";
import { Worker } from "node:worker_threads";
import {
  createProfileHooks,
  insidePackage,
  resolveProfileModules,
} from "./profile-loader.mjs";
import { guardProperty, guards, wrap, forwardExport, verifyFingerprint } from "./profile-callable.mjs";
import { versionMatches } from "./profile-eval.mjs";
import { AwError } from "./transport.mjs";

export { functionCodeSha256 } from "./profile-callable.mjs";

const active = new Map();
let originalLoad;
let dispatchLoad;

function applicationURL(from) {
  if (from instanceof URL) return from.href;
  if (from?.startsWith("file:")) return new URL(from).href;
  const path = resolve(from ?? process.cwd());
  return pathToFileURL(
    existsSync(path) && statSync(path).isDirectory()
      ? join(path, "index.mjs")
      : path,
  ).href;
}

function resolveRequire(require, specifier) {
  try {
    return require.resolve(specifier);
  } catch (error) {
    if (
      ["MODULE_NOT_FOUND", "ERR_PACKAGE_PATH_NOT_EXPORTED"].includes(error.code)
    )
      return undefined;
    throw error;
  }
}

function readPackage(path) {
  if (!existsSync(path)) return undefined;
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch (cause) {
    throw new AwError("source_probe_package_mismatch", { cause });
  }
}

function findPackage(require, name) {
  const manifest = resolveRequire(require, name + "/package.json");
  const entry = resolveRequire(require, name);
  const candidates = [];
  if (manifest) candidates.push(manifest);
  if (entry?.startsWith("/")) {
    for (let dir = dirname(entry); dir !== dirname(dir); dir = dirname(dir))
      candidates.push(join(dir, "package.json"));
  }
  for (const path of require.resolve.paths(name) ?? [])
    candidates.push(join(path, name, "package.json"));
  for (const path of candidates) {
    const metadata = readPackage(path);
    if (metadata?.name === name)
      return { root: realpathSync(dirname(path)), metadata };
  }
  throw new AwError("source_probe_package_missing");
}

// Node exposes a CJS cache. For ESM the in-process debugger can enumerate
// parsed file URLs without importing modules or running package initializers.
function parsedFiles() {
  const urls = new Set();
  const inspector = new Inspector();
  inspector.connect();
  try {
    inspector.on("Debugger.scriptParsed", ({ params }) => urls.add(params.url));
    let failure;
    inspector.post("Debugger.enable", (error) => {
      failure = error;
    });
    if (failure) throw failure;
  } finally {
    inspector.disconnect();
  }
  return urls;
}

function loaderWorker(options, names) {
  const worker = new Worker(new URL("./profile-loader.mjs", import.meta.url), {
    execArgv: [],
    // Do not run the application's preloads while resolving fingerprints.
    env: {},
    workerData: { profileResolution: { options, names } },
  });
  return once(worker, "message")
    .then(([value]) => value)
    .finally(() => worker.terminate());
}

// Only accessors installed by this source may be read during seam discovery.
const guardGetters = new WeakSet();

function descriptorValue(descriptor) {
  return guardGetters.has(descriptor?.get)
    ? descriptor.get()
    : descriptor?.value;
}

function ownValue(owner, property) {
  if (owner == null) return undefined;
  return descriptorValue(Object.getOwnPropertyDescriptor(owner, property));
}

function targetPath(target, commonJS) {
  return target.qualname === "default" && typeof commonJS === "function"
    ? []
    : target.qualname.split(".");
}

function inspectSeam(exports, target, cjs) {
  const commonJS = cjs ? exports.value : undefined;
  const path = targetPath(target, commonJS);
  const root = cjs && path.length ? commonJS : exports;
  const key = path.pop() ?? "value";
  const owner = path.reduce(ownValue, root);
  const descriptor =
    owner != null ? Object.getOwnPropertyDescriptor(owner, key) : undefined;
  if (typeof descriptorValue(descriptor) !== "function")
    throw new AwError("source_verify_target_missing", { message: target.id });
  return { owner, key, descriptor };
}

function sharedCommonJS(file) {
  if (!file.path || file.importURL !== pathToFileURL(file.path).href) return;
  const cached = Module._cache[file.path];
  if (cached?.loaded && !types.isModuleNamespaceObject(cached.exports)) return cached;
}

function verifyGuard(exports, target, cjs) {
  const { descriptor } = inspectSeam(exports, target, cjs);
  const guard = guards.get(descriptorValue(descriptor));
  if (guard?.target !== target)
    throw new AwError("source_verify_unwritable_export", { message: target.id });
  if (guard.live) verifyReplacement(target, guard.native, guard.live());
}

function verifyReplacement(target, original, current) {
  if (current === original) return;
  if (typeof current !== "function")
    throw new AwError("source_verify_target_missing", { message: target.id });
  verifyFingerprint(target, current);
}

function addDispatcher() {
  if (dispatchLoad) return;
  originalLoad = Module._load;
  const previous = originalLoad;
  function load(request, parent, isMain) {
    let value = Reflect.apply(previous, this, arguments);
    // Another loader can retain a reference to a detached dispatcher.
    if (dispatchLoad !== load || Module.isBuiltin(request)) return value;
    // Package imports and aliases can reach the same file under unrelated names.
    let filename;
    try {
      filename = Module._resolveFilename(request, parent, isMain);
    } catch {
      // Earlier loader customizations can return virtual CommonJS values.
      return value;
    }
    for (const patches of active.values()) {
      if (filename.startsWith(patches.root + "/"))
        value = patches.bindCJS(filename)?.exports ?? value;
    }
    return value;
  }
  Module._load = dispatchLoad = load;
}

// A cycle can capture the hoisted function before its verified guard exists.
export function callHoisted(guard, receiver, args, newTarget) {
  if (!guard) throw new AwError("source_unavailable");
  return newTarget ? Reflect.construct(guard, args, newTarget) : Reflect.apply(guard, receiver, args);
}

export function bindProfileExports(id, names, namespace, setters) {
  const owner = active.get(id);
  if (owner) return owner.bindESM(names, namespace, setters);
  // Teardown can finish while the backing module is still evaluating.
  for (const [key, set] of Object.entries(setters)) set(namespace[key]);
}

function restoreAll(actions) {
  let failure;
  for (const restore of actions.reverse()) {
    try {
      restore();
    } catch (error) {
      failure ??= error;
    }
  }
  return failure;
}

export class ProfilePatches {
  constructor(profile, options, custom) {
    this.id = randomUUID();
    this.parentURL = applicationURL(options.resolveFrom);
    const require = createRequire(this.parentURL);
    const { root, metadata } = findPackage(require, profile.package.name);
    if (!versionMatches(metadata.version, profile.package.versions))
      throw new AwError("source_probe_package_mismatch");
    this.root = root;
    this.packageVersion = metadata.version;
    this.modules = new Map();
    this.restores = [];
    this.bound = new WeakMap();
    this.properties = new Set();
    this.collected = new FinalizationRegistry((ref) =>
      this.properties.delete(ref),
    );
    this.enabled = new Int32Array(new SharedArrayBuffer(4));
    for (const target of profile.targets) {
      let resolved = target;
      const pins = target.code_sha256;
      if (pins && typeof pins === "object") {
        if (!Object.hasOwn(pins, metadata.version))
          throw new AwError("source_probe_package_mismatch");
        resolved = Object.freeze({ ...target, code_sha256: pins[metadata.version] });
      }
      if (!this.modules.has(target.module)) {
        const found = resolveRequire(require, target.module);
        const path =
          found?.startsWith("/") &&
          insidePackage(pathToFileURL(found).href, root)
            ? found
            : undefined;
        this.modules.set(target.module, {
          name: target.module,
          path,
          targets: [],
        });
      }
      this.modules.get(target.module).targets.push(resolved);
    }
    this.loaderOptions = {
      id: this.id,
      root,
      parentURL: this.parentURL,
      bridge: import.meta.url,
      custom,
      enabled: this.enabled,
      modules: [...this.modules].map(([name, { targets }]) => [
        name,
        targets
          .filter(({ qualname }) => !qualname.includes("."))
          .map(({ qualname }) => qualname),
      ]),
    };
  }

  async probe() {
    const pinned = new Map();
    for (const file of this.modules.values()) {
      const targets = file.targets.filter(target => target.code_sha256);
      if (targets.length) pinned.set(file, targets);
    }
    const names = [...pinned.keys()].map(file => file.name);
    if (!names.length) return;
    const loaded = parsedFiles();
    if ([...loaded].some((url) => insidePackage(url, this.root))) {
      let urls;
      if (Module.registerHooks) {
        const hook = Module.registerHooks({
          resolve: createProfileHooks(this.loaderOptions).resolve,
        });
        try {
          urls = resolveProfileModules(names, this.loaderOptions);
        } finally {
          hook.deregister();
        }
      } else {
        urls = await loaderWorker(this.loaderOptions, names);
      }
      for (const [name, url] of urls) this.modules.get(name).importURL = url;
    }
    for (const [file, fingerprinted] of pinned) {
      function verify(exports, cjs) {
        for (const target of fingerprinted) {
          const { descriptor } = inspectSeam(exports, target, cjs);
          verifyFingerprint(target, descriptorValue(descriptor));
        }
      }
      const cached = Module._cache[file.path];
      if (cached?.loaded && !types.isModuleNamespaceObject(cached.exports))
        verify({ value: cached.exports }, true);
      const requireURL = file.path && pathToFileURL(file.path).href;
      const url = file.importURL ?? requireURL;
      if (
        loaded.has(url) &&
        (url !== requireURL ||
          !cached ||
          types.isModuleNamespaceObject(cached.exports))
      ) {
        verify(await import(url), false);
      }
    }
  }

  install(invoke, onFailure) {
    if ([...active.values()].some((other) => other.root === this.root))
      throw new AwError("source_verify_duplicate_binding");
    this.invoke = invoke;
    this.onFailure = onFailure;
    active.set(this.id, this);
    addDispatcher();
    const loader = createProfileHooks(this.loaderOptions);
    try {
      if (Module.registerHooks) {
        this.hook = Module.registerHooks({
          resolve: loader.resolve,
          load: loader.load,
        });
      } else {
        const url = new URL("./profile-loader.mjs", import.meta.url);
        url.searchParams.set("source", this.id);
        register(url, { data: this.loaderOptions });
      }
      for (const [name, url] of resolveProfileModules(
        this.modules.keys(),
        this.loaderOptions,
      ))
        this.modules.get(name).importURL = url;
      Atomics.store(this.enabled, 0, 1);
    } catch (error) {
      this.restore();
      throw error;
    }
  }

  bindCJS(filename, verifying = false) {
    const cached = Module._cache[filename];
    if (!cached?.loaded) return;
    const url = pathToFileURL(filename).href;
    const namespace = types.isModuleNamespaceObject(cached.exports);
    let matched;
    for (const file of this.modules.values()) {
      const requireEntry = file.path === filename;
      if (!requireEntry && (file.importURL !== url || !this.loaderOptions.custom.has(file.name)))
        continue;
      matched = cached;
      // An import-only file can expose a distinct CommonJS value, including
      // ESM's "module.exports". Only a declared require entry owns CJS patches.
      if (!namespace && !requireEntry) {
        for (const target of file.targets)
          verifyGuard({ value: cached.exports }, target, true);
        continue;
      }
      try {
        if (namespace) {
          // require(esm) can return the raw namespace behind the import facade.
          this.bindESM([file.name], cached.exports);
          continue;
        }
        for (const target of file.targets) {
          this.patch(
            cached,
            "exports",
            Object.getOwnPropertyDescriptor(cached, "exports"),
            target,
            targetPath(target, cached.exports),
          );
        }
      } catch (error) {
        if (verifying) throw error;
        this.onFailure(error);
      }
    }
    return matched;
  }

  bindESM(names, namespace, setters) {
    const wrappedExports = new Set();
    try {
      for (const name of names) {
        const file = this.modules.get(name);
        for (const target of file.targets) {
          const { owner, key, descriptor } = inspectSeam(
            namespace,
            target,
            false,
          );
          if (owner === namespace && setters) {
            if (wrappedExports.has(key))
              throw new AwError("source_verify_duplicate_binding");
            wrappedExports.add(key);
            verifyFingerprint(target, descriptor.value);
            const guarded = wrap(
              descriptor.value,
              target,
              this.invoke,
              () => namespace[key],
            );
            setters[key](guarded);
            this.restores.push(() => {
              const native = namespace[key];
              setters[key](
                typeof native === "function"
                  ? forwardExport(namespace, key)
                  : native,
              );
            });
          } else {
            this.patch(owner, key, descriptor, target);
          }
        }
        if (setters) file.bound = true;
      }
    } catch (error) {
      if (!setters) throw error;
      this.onFailure(error);
    }
  }

  patch(owner, key, descriptor, target, rest = [], undo) {
    owner = guards.get(owner)?.native ?? owner;
    const source = this;
    function descend(value, target, [key, ...tail], undo) {
      const parent = guards.get(value)?.native ?? value;
      const child =
        parent != null && Object.getOwnPropertyDescriptor(parent, key);
      source.patch(parent, key, child, target, tail, undo);
    }
    const known = this.bound.get(owner)?.get(key);
    if (known) {
      if (!known.installed())
        throw new AwError("source_verify_duplicate_binding");
      known.add(target, rest, undo);
      return;
    }
    if (!descriptor || !Object.hasOwn(descriptor, "value"))
      throw new AwError("source_verify_target_missing", { message: target.id });
    // A read-only intermediate binding already keeps its owner stable.
    if (rest.length && !descriptor.writable) {
      descend(descriptor.value, target, rest, undo);
      return;
    }

    const paths = new Map();
    let leaf;
    let native = descriptor.value;
    let exposed = native;
    function add(target, rest, undo) {
      if (paths.has(target)) return;
      const previous = exposed;
      if (rest.length) descend(native, target, rest, undo);
      else {
        if (leaf) throw new AwError("source_verify_duplicate_binding");
        exposed = guardProperty(native, target, source.invoke, !!undo);
        native = guards.get(exposed).native;
        leaf = target;
      }
      paths.set(target, rest);
      undo?.push(() => {
        paths.delete(target);
        if (!rest.length) {
          leaf = undefined;
          native = exposed = previous;
        }
      });
    }
    function write(value, undo) {
      if (exposed === value) return;
      for (const [target, rest] of paths)
        if (rest.length) descend(value, target, rest, undo);
      exposed = leaf ? guardProperty(value, leaf, source.invoke, true) : value;
      native = leaf ? guards.get(exposed).native : value;
    }
    function set(value) {
      const undo = [];
      try {
        if (this === owner) return write(value, undo);
        const slot = source.bound.get(this)?.get(key);
        if (slot?.installed()) return slot.write(value, undo);
        const own = Object.getOwnPropertyDescriptor(this, key);
        if (own ? !own.writable : !Object.isExtensible(this)) return;
        const data = own ?? {
          configurable: true,
          enumerable: true,
          writable: true,
        };
        for (const [target, rest] of paths)
          source.patch(this, key, { ...data, value }, target, rest, undo);
      } catch (error) {
        source.onFailure(restoreAll(undo) ?? error);
      }
    }
    add(target, rest, undo);
    const get = () => exposed;
    const installed = () => {
      const current = Object.getOwnPropertyDescriptor(owner, key);
      return descriptor.writable
        ? current?.get === get
        : current?.value === exposed;
    };
    const guarded = descriptor.writable
      ? {
          get,
          set,
          enumerable: descriptor.enumerable,
          configurable: descriptor.configurable,
        }
      : { ...descriptor, value: exposed };
    const previous = undo && Object.getOwnPropertyDescriptor(owner, key);
    if (!Reflect.defineProperty(owner, key, guarded))
      throw new AwError("source_verify_unwritable_export", {
        message: target.id,
      });
    if (descriptor.writable) guardGetters.add(get);
    const restore = () => {
      if (
        installed() &&
        !Reflect.defineProperty(owner, key, { ...descriptor, value: native })
      )
        throw new AwError("source_cleanup_unconfirmed");
    };
    // Only the owner keeps its patch alive; dead instances need no restoration.
    const record = { add, installed, restore, write };
    if (!this.bound.has(owner)) this.bound.set(owner, new Map());
    this.bound.get(owner).set(key, record);
    const ref = new WeakRef(record);
    this.properties.add(ref);
    this.collected.register(record, ref, ref);
    undo?.push(() => {
      const restored = previous
        ? Reflect.defineProperty(owner, key, previous)
        : Reflect.deleteProperty(owner, key);
      if (!restored) throw new AwError("source_cleanup_unconfirmed");
      this.bound.get(owner).delete(key);
      this.properties.delete(ref);
      this.collected.unregister(ref);
    });
  }

  verifyCurrent(target, original, current) {
    try {
      verifyReplacement(target, original, current);
    } catch (error) {
      this.onFailure(error);
    }
  }

  checkInstalled() {
    for (const ref of this.properties) {
      if (ref.deref()?.installed() === false)
        throw new AwError("source_verify_unwritable_export");
    }
    // Recheck both routes before registration without running module loaders again.
    for (const name of this.loaderOptions.custom) {
      const file = this.modules.get(name);
      const { namespace } = file;
      const cached = file.path && Module._cache[file.path];
      if (!file.importURL || (cached?.loaded && file.importURL !== pathToFileURL(file.path).href)) {
        const value = cached?.exports;
        for (const target of file.targets) verifyGuard({ value }, target, true);
      }
      if (!namespace) continue;
      const commonJS = sharedCommonJS(file);
      for (const target of file.targets) {
        if (commonJS) {
          verifyGuard({ value: commonJS.exports }, target, true);
          if (namespace.default !== commonJS.exports)
            verifyGuard({ value: namespace.default }, target, true);
          // Node exposes only statically detectable CJS names as ESM snapshots.
          if (!Object.hasOwn(namespace, target.qualname.split(".")[0])) continue;
        }
        verifyGuard(namespace, target, false);
      }
    }
  }

  #assertActive() {
    if (!active.has(this.id)) throw new AwError("source_unavailable");
  }

  async verify() {
    // Another package may have suspended verification while teardown restored all owners.
    this.#assertActive();
    const loaded = parsedFiles();
    for (const file of this.modules.values()) {
      if (file.path) this.bindCJS(file.path, true);
      if (!file.path && !file.importURL)
        throw new AwError("source_verify_target_missing", {
          message: file.name,
        });
      const url = file.importURL;
      if (!url || !loaded.has(url) || file.bound || sharedCommonJS(file)) continue;
      // The raw namespace pre-dates our facade. Only mutable nested seams can
      // still be confirmed, since existing named imports hold the raw binding.
      const namespace = await import(
        `aw-profile:${this.id}:original:${encodeURIComponent(url)}`
      );
      this.#assertActive();
      this.bindESM([file.name], namespace);
    }
    for (const name of this.loaderOptions.custom) {
      const file = this.modules.get(name);
      // A distinct require build is checked by the dispatcher when first loaded.
      if (file.importURL) {
        const namespace = await import(file.importURL);
        this.#assertActive();
        file.namespace = namespace;
      } else {
        createRequire(this.parentURL)(file.path);
        this.#assertActive();
      }
    }
  }

  restore() {
    Atomics.store(this.enabled, 0, 0);
    this.hook?.deregister();
    active.delete(this.id);
    if (!active.size && dispatchLoad) {
      if (Module._load === dispatchLoad) Module._load = originalLoad;
      dispatchLoad = originalLoad = undefined;
    }
    for (const ref of this.properties) {
      const record = ref.deref();
      if (record) this.restores.push(record.restore);
    }
    this.properties.clear();
    this.bound = new WeakMap();
    const failure = restoreAll(this.restores.splice(0));
    if (failure) throw failure;
  }
}
