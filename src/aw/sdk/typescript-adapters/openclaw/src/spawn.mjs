/** Open the approved directory in the process that will spawn the shell. */
import { spawn } from "node:child_process";
import { closeSync, constants, fstatSync, openSync, realpathSync } from "node:fs";
import { installVerifiedPatch } from "../../../../crates/aw-adapter/native/shared/js-runtime/module-patch.mjs";

const worker = "/node_modules/openclaw/dist/process/spawn-broker/worker.js";

// Loading this module in the pinned broker installs the same check used for direct launches.
if (process.argv[1]?.endsWith(worker)) {
  const anchor = "spawn(message.argv[0], message.argv.slice(1), message.options)";
  installVerifiedPatch({
    target: worker, digest: "a37061faba159b0ef1009e1e25b0d8140e7fa81667e5157b1be5b2f77b6e440d",
    patches: [
      { anchor, replacement: "launchExec(message.argv[0], message.argv.slice(1), message.options)" },
      { anchor: 'import { spawn, spawnSync }', replacement:
        'import { launchExec } from ' + JSON.stringify(import.meta.url) + ';\nimport { spawn, spawnSync }' },
    ],
  });
}

export function launchExec(command, args, options) {
  const cwd = options.cwd;
  if (!cwd?.awExecDirectory) return spawn(command, args, options);
  const { path, dev, ino } = cwd.awExecDirectory;
  const fd = openSync(path, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  try {
    const pinned = `/proc/self/fd/${fd}`;
    const stat = fstatSync(fd, { bigint: true });
    if (String(stat.dev) !== dev || String(stat.ino) !== ino || realpathSync(pinned) !== path)
      throw Error("OpenClaw approved exec directory changed");
    return spawn(command, args, { ...options, cwd: pinned });
  } finally {
    closeSync(fd);
  }
}
