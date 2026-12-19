/** Resolve the same package export and version as the application's SDK. */
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { types } from "node:util";
import { functionCodeSha256, ProfileSource } from "@anolisa/aw-sdk/profile-source";

const profile = JSON.parse(readFileSync(0, "utf8"));
const [target] = profile.targets;
const require = createRequire(import.meta.url);
let url;
try {
  url = import.meta.resolve(target.module);
} catch (error) {
  if (error.code !== "ERR_PACKAGE_PATH_NOT_EXPORTED") throw error;
}

// A CommonJS namespace can omit dynamically assigned properties. Inspect
// module.exports for that route, including a directly exported function.
const namespace = url ? await import(url) : require(target.module);
const cached = url && require.cache[fileURLToPath(url)];
const commonJS = !url || (cached?.loaded && !types.isModuleNamespaceObject(cached.exports));
function unwritable() {
  writeFileSync(process.argv[1], "unwritable_export");
  process.exit(1);
}

// Node snapshots the CommonJS default before the SDK can guard module.exports.
if (commonJS && url && target.qualname === "default") unwritable();
let fn = commonJS && cached ? cached.exports : namespace;
if (!(commonJS && target.qualname === "default" && typeof fn === "function")) {
  const path = target.qualname.split(".");
  for (const [index, key] of path.entries()) {
    const descriptor = Object.getOwnPropertyDescriptor(fn, key);
    // The SDK supplies a facade for ESM exports and patches object properties in place.
    if (descriptor && !types.isModuleNamespaceObject(fn) && !descriptor.configurable &&
        (descriptor.writable || index === path.length - 1)) unwritable();
    fn = descriptor?.value;
  }
}
target.code_sha256 = functionCodeSha256(fn);
const source = await ProfileSource.probe(profile);
writeFileSync(process.argv[1], JSON.stringify({
  digest: target.code_sha256,
  release: source.packageVersion,
}));
