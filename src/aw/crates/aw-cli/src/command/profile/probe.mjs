/** Resolve the same package exports and version as the application's SDK. */
import { readFileSync, statSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { types } from "node:util";
import { functionCodeSha256, ProfileSource } from "@anolisa/aw-sdk/profile-source";

const profile = JSON.parse(readFileSync(0, "utf8"));
const [target] = profile.targets;
const [, resolveFrom, result] = process.argv;
const parentURL = pathToFileURL(
  statSync(resolveFrom).isDirectory() ? join(resolveFrom, "index.mjs") : resolveFrom,
);
const require = createRequire(parentURL);

function resolveExport(resolve) {
  try {
    return resolve(target.module);
  } catch (error) {
    // A package may declare only one of the two export conditions.
    if (error.code !== "ERR_PACKAGE_PATH_NOT_EXPORTED") throw error;
  }
}

const url = resolveExport(name => import.meta.resolve(name, parentURL));
const requirePath = resolveExport(require.resolve);
if (!url && !requirePath) throw new Error("No import or require entry");
const namespace = url && await import(url);
const importPath = url && fileURLToPath(url);
const cached = importPath && require.cache[importPath];
const commonJS = cached?.loaded && !types.isModuleNamespaceObject(cached.exports);
// An ESM file can expose a separate require() value under "module.exports".
const separate = url && requirePath && (importPath !== requirePath ||
  (!commonJS && Object.hasOwn(namespace, "module.exports")));

function reject() {
  writeFileSync(result, separate ? "incompatible_exports" : "unwritable_export");
  process.exit(1);
}

function fingerprint(value, isRequire) {
  if (isRequire && target.qualname === "default" && typeof value === "function")
    return functionCodeSha256(value);
  const path = target.qualname.split(".");
  for (const [index, key] of path.entries()) {
    const descriptor = value != null && Object.getOwnPropertyDescriptor(value, key);
    // ESM facades supply the top-level binding. Object properties are patched in place.
    if (!descriptor) reject();
    const facade = !isRequire && index === 0 && !commonJS;
    if (!facade && !descriptor.configurable && (descriptor.writable || index === path.length - 1))
      reject();
    value = descriptor.value;
  }
  if (typeof value !== "function") reject();
  return functionCodeSha256(value);
}

if (url) {
  // Only a shared CommonJS entry can be patched through module.exports.
  // Node snapshots its default and can omit dynamically assigned names.
  if (commonJS && (importPath !== requirePath || target.qualname === "default"))
    reject();
  target.code_sha256 = fingerprint(commonJS ? cached.exports : namespace, false);
}
if (requirePath && (!url || separate)) {
  const digest = fingerprint(require(target.module), true);
  if (url && digest !== target.code_sha256) reject();
  target.code_sha256 = digest;
}
const source = await ProfileSource.probe(profile, { resolveFrom });
writeFileSync(result, JSON.stringify({
  digest: target.code_sha256,
  release: source.packageVersion,
}));
