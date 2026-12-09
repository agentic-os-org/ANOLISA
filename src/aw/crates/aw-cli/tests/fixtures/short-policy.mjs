import { createHash } from "node:crypto";
import { copyFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath, join } from "node:path";

const fixture = fileURLToPath(new URL("../../../../tests/fixtures/aw.v1alpha2.yaml", import.meta.url));

export function writeShortPolicy(config, directory, capabilities, targets) {
  mkdirSync(directory, { recursive: true, mode: 0o700 });
  const bound = structuredClone(config);
  bound.spec.events = {};
  const binding = { apiVersion: "aw-deployment/v1alpha1", configuration: bound, capabilities };
  if (targets) binding.targets = targets;
  const policy = join(directory, "aw.yaml");
  copyFileSync(fixture, policy);
  writeFileSync(join(directory, "aw.deployment.json"), JSON.stringify(binding), { mode: 0o600 });
  return policy;
}

export function shortPolicyDigest() {
  return createHash("sha256").update(readFileSync(fixture)).digest("hex");
}
