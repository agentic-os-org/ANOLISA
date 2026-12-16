/** Join a direct request to the embedded client's actual history selection. */
import { installVerifiedPatch } from "../shared/js-runtime/module-patch.mjs";

// Gateway captures plugin dependencies in a second package tree. Each
// copy must independently match the published digest and unique anchor.
// The coordinator's local runId falls back to the session ID. Only the
// original run parameter can identify the turn that requested recovery.
const client = "const activeSession = session;";
installVerifiedPatch({
  allowVerifiedCopies: true,
  target: "/node_modules/openclaw/dist/compact-lmmQAHsq.mjs",
  digest: "ea05e2d13ba20eb901da20ff5157ef78eed778b94df63b721fdda352752520bc",
  anchor: client,
  replacement: client + `
    if (!serverResult) globalThis[Symbol.for("aw.openclaw.compact")]?.bindClient(
      session, params.preparedModelRuntime, params.sessionId, trigger, params.runId);`,
});

const selected = 'if (this.currentExtensionRunner.hasHandlers("session_before_compact")) {';
installVerifiedPatch({
  allowVerifiedCopies: true,
  target: "/node_modules/openclaw/dist/resource-loader-v8341X6T.mjs",
  digest: "6c560f0d721601c1fe84f297f26f23e82e0bc6d29c5da05126a75b2b92719083",
  anchor: selected,
  replacement: `await globalThis[Symbol.for("aw.openclaw.compact")]?.selected(this, preparation);
    ` + selected,
});
