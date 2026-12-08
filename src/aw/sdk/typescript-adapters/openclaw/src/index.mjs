/** Application entry points for the pinned OpenClaw exec approval profile. */
import { fileURLToPath } from "node:url";

export { installOpenClawExecApprovals } from "./approvals.mjs";

export const openClawApprovalPluginDirectory = fileURLToPath(
  new URL("../../../../crates/aw-adapter/native/openclaw/approvals/", import.meta.url),
);
