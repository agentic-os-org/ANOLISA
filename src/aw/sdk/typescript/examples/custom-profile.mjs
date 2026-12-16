/** Generate a pinned tool profile from the same package the application imports. */
import { writeFileSync } from "node:fs";
import { functionCodeSha256 } from "@anolisa/aw-sdk/profile-source";
import { run } from "app-tools";

const profile = {
  version: "aw-instrumentation-profile/v1alpha1",
  id: "application.tools",
  origin: "custom",
  runtime: "js",
  package: { name: "app-tools", versions: "==1.0.0" },
  targets: [{
    id: "run",
    module: "app-tools",
    qualname: "run",
    call: "sync",
    code_sha256: functionCodeSha256(run),
    hooks: {
      "tool.before": {
        mode: "control",
        effects: ["observe", "block"],
        failure_actions: ["report", "block"],
      },
    },
    fields: {
      tool_name: { const: "run" },
      input: { from: "arg.0", codec: "json" },
    },
  }],
};

writeFileSync("tools.json", JSON.stringify(profile, null, 2) + "\n", {
  flag: "wx",
  mode: 0o600,
});
