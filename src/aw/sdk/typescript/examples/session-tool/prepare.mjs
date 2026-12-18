/** Prepare a private, app-owned Node deployment from a trusted installed package. */
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import { createRequire, findPackageJSON } from "node:module";
import { join, resolve } from "node:path";
import { parseArgs } from "node:util";
import { functionCodeSha256 } from "@anolisa/aw-sdk/profile-source";

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    help: { type: "boolean", short: "h" },
    out: { type: "string", default: ".aw-session-tool" },
    "allow-session": { type: "string" },
    "sec-core": { type: "string" }, socket: { type: "string" },
  },
});
if (values.help) {
  console.log("node prepare.mjs <package#export> <session-field> [--allow-session ID] [--sec-core PROVIDER [--socket PATH]] [--out NEW_DIR]");
  process.exit(0);
}
for (const flag of ["allow-session", "sec-core", "socket"]) {
  if (values[flag] !== undefined && !values[flag].trim()) throw Error(`--${flag} requires a value`);
}
const [qualified, sessionFrom] = positionals;
const [pkg, name, extra] = qualified?.split("#") ?? [];
if (positionals.length !== 2 || !pkg || !name || extra !== undefined ||
    !/^(?:@[\w.-]+\/)?[\w-][\w.-]*$/.test(pkg) || !/^[A-Za-z_$][\w$]*$/.test(name))
  throw Error("expected <package#export> <session field>, e.g. app-tools#readArtifact arg.1");
if (values.socket !== undefined && !values["sec-core"])
  throw Error("--socket requires --sec-core");
const entry = resolve("package.json");
const require = createRequire(entry);
const version = JSON.parse(fs.readFileSync(findPackageJSON(pkg, entry), "utf8")).version;
const fn = require(pkg)[name];
if (typeof fn !== "function") throw Error(`missing function export: ${qualified}`);
const profile = JSON.stringify({
  version: "aw-instrumentation-profile/v1alpha1", id: "application.tool",
  runtime: "js", origin: "custom", package: { name: pkg, versions: "==" + version },
  targets: [{ id: "tool", module: pkg, qualname: name, call: "async", code_sha256: functionCodeSha256(fn),
    fields: { input: { from: "arg.0", codec: "json" }, session_id: { from: sessionFrom, codec: "text" },
      tool_name: { const: name }, call_id: { from: "arg.2", codec: "text" } },
    hooks: { "tool.before": { mode: "control", effects: ["observe", "block"], failure_actions: ["report", "block"] } },
  }],
}, null, 2);
const dir = resolve(values.out);
const policyFile = join(dir, "aw.yaml");
const configFile = join(dir, "effective.json");
const descriptorFile = join(dir, "descriptor.json");
const profileFile = join(dir, "profile.json");
const providers = {};
const rows = [];
const tool = JSON.stringify(["native:sdk:" + name]);
if (values["sec-core"]) {
  providers.scanner = {
    protocol: "aw-provider/v1alpha2", timeout_ms: 3000, max_output_bytes: 8192,
    transport: { type: "stdio", location: "agent",
      argv: [resolve(values["sec-core"]), "--transport", "daemon", "--socket", resolve(values.socket ?? "/run/agent-sec-core/daemon.sock")] },
    config: { version: 1, mode: "block", pii: { input_mode: "block", output_mode: "observe" } },
  };
  rows.push(`    - id: scan
      provider: scanner
      operation: scan_tool_input
      effects: [observe, block]
      tools: ${tool}
      mode: enforce`);
}
if (values["allow-session"] !== undefined) {
  const argv = ["/usr/bin/jq", "--arg", "allowed", values["allow-session"], ".session_id != $allowed"];
  rows.push(`    - id: session
      command: ${JSON.stringify(argv)}
      tools: ${tool}
      mode: enforce`);
}
const configuration = {
  apiVersion: "aw/v1alpha1", kind: "AWConfiguration", metadata: { name: "session-tool" },
  spec: {
    daemon: { startup: "external", endpoint: "auto", state_dir: join(dir, "state") },
    execution: { guarantee: "native_hook", default_event_budget_ms: 5000 },
    audit: { enabled: true, payload: "metadata_only" },
    agents: { app: { adapter: "sdk", argv: [process.execPath], sdk: { profile_files: [
      { path: profileFile, sha256: createHash("sha256").update(profile).digest("hex") },
    ] } } }, providers, events: {},
  },
};
fs.mkdirSync(dir, { mode: 0o700 });
try {
  const write = (file, data) => fs.writeFileSync(file, data, { flag: "wx", mode: 0o600 });
  const bootstrap = { profile, requireSessionField: true, resolveFrom: entry };
  // Run the same cold preload as the application, before connecting to AW.
  const probeFile = join(dir, "probe.json");
  write(probeFile, JSON.stringify(bootstrap));
  execFileSync(process.execPath, ["--import", "@anolisa/aw-sdk/profile-preload", "-e", "require(process.argv[1])", pkg], {
    env: { ...process.env, AW_PROFILE_BOOTSTRAP: probeFile }, timeout: 10000,
  });
  fs.unlinkSync(probeFile);
  write(profileFile, profile);
  if (rows.length) {
    write(policyFile, "apiVersion: aw/v1alpha2\nproviders: {}\nhooks:\n  tool.before:\n" + rows.join("\n") + "\n");
    write(join(dir, "aw.deployment.json"), JSON.stringify({
      apiVersion: "aw-deployment/v1alpha1", configuration, capabilities: {},
    }, null, 2));
  } else {
    // Short policies subscribe only to routed steps. Keep the native SDK's
    // metadata route when the application requests auditing without consumers.
    configuration.spec.events["tool.before"] = { enabled: true, required: true, steps: [] };
    write(policyFile, JSON.stringify(configuration, null, 2));
  }
  const descriptor = execFileSync(process.env.AW_BINARY ?? "aw", [
    "config", "descriptor", "--config", policyFile, "--agent", "app", "--write-config", configFile,
  ], { timeout: 10000 });
  fs.writeFileSync(descriptorFile, descriptor, { flag: "wx", mode: 0o400 });
  write(join(dir, "bootstrap.json"), JSON.stringify({
    ...bootstrap, descriptorFile, configFile,
  }));
  console.log(policyFile);
} catch (error) {
  fs.rmSync(dir, { recursive: true, force: true });
  throw error;
}
