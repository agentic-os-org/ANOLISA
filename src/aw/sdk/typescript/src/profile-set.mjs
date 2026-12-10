/** One patch owner per package and one capability ceiling per process. */
import { createHash } from "node:crypto";
import { versionMatches } from "./profile-eval.mjs";
import { ProfilePatches } from "./profile-patch.mjs";
import { AwError } from "./transport.mjs";

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  // JSON.stringify would reorder integer release keys after sorting them.
  const members = Object.keys(value).sort().map((key) =>
    `${JSON.stringify(key)}:${canonical(value[key])}`);
  return `{${members.join(",")}}`;
}

// Only custom files pin their original bytes.
export function profileDigests(profiles, documents) {
  return Object.fromEntries(documents.map((doc, i) => {
    const input = profiles[i];
    const raw = typeof input === "string" || input instanceof Uint8Array;
    const bytes = doc.origin === "custom" && raw ? input : canonical(doc);
    return [doc.id, createHash("sha256").update(bytes).digest("hex")];
  }));
}

export function verifyProfileBinding(binding, digests, capabilities) {
  if (!binding) return;
  const equal = (a, b) => canonical(a) === canonical(b);
  const normalized = (value) => Object.fromEntries(
    Object.entries(value).map(([event, effects]) => [event, [...effects].sort()]),
  );
  if (
    binding.runtime !== "js" ||
    !equal(binding.profiles, digests) ||
    !equal(normalized(binding.events), normalized(capabilities.events)) ||
    !equal(binding.failure_actions, capabilities.failure_actions ?? {})
  ) throw new AwError("source_profile_binding_mismatch");
}

export class ProfileSet {
  constructor(profiles, documents, targets, options) {
    this.digests = profileDigests(profiles, documents);
    this.hasCustom = documents.some(doc => doc.origin === "custom");
    this.targets = targets;
    const ids = new Set(documents.map(({ id }) => id));
    const seams = new Set(this.targets.map(({ module, qualname }) => `${module}:${qualname}`));
    if (ids.size !== documents.length || seams.size !== this.targets.length)
      throw new AwError("source_profile_binding_mismatch");
    const groups = Map.groupBy(documents, (doc) => doc.package.name);
    this.owners = new Map();
    this.patches = [];
    for (const docs of groups.values()) {
      const targets = docs.flatMap((doc) => doc.targets);
      const custom = new Set(docs.filter(doc => doc.origin === "custom")
        .flatMap(doc => doc.targets.map(target => target.module)));
      const patches = new ProfilePatches({ ...docs[0], targets }, options, custom);
      if (docs.some(({ package: spec }) => !versionMatches(patches.packageVersion, spec.versions)))
        throw new AwError("source_probe_package_mismatch");
      this.patches.push(patches);
      for (const file of patches.modules.values())
        for (const target of file.targets) this.owners.set(target, patches);
    }
    this.packageVersion = this.patches[0].packageVersion;
  }

  registrationDigests(binding, capabilities) {
    verifyProfileBinding(binding, this.digests, capabilities);
    return binding && this.hasCustom ? this.digests : undefined;
  }

  checkInstalled() {
    for (const patches of this.patches) patches.checkInstalled();
  }

  async probe() {
    for (const patches of this.patches) await patches.probe();
  }

  install(invoke, onFailure) {
    this.installed = [];
    try {
      for (const patches of this.patches) {
        patches.install(invoke, onFailure);
        this.installed.push(patches);
      }
    } catch (error) {
      this.restore();
      throw error;
    }
  }

  async verify() {
    for (const patches of this.patches) await patches.verify();
    this.checkInstalled();
  }

  verifyCurrent(target, ...args) {
    this.owners.get(target).verifyCurrent(target, ...args);
  }

  restore() {
    let failure;
    for (const patches of this.installed?.splice(0).reverse() ?? []) {
      try {
        patches.restore();
      } catch (error) {
        failure ??= error;
      }
    }
    if (failure) throw failure;
  }
}
