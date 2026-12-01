import { appendFileSync } from "node:fs";
import { join } from "node:path";

export default {
  id: "approval-fixture", name: "Native approval fixture",
  register(api) {
    api.on("gateway_start", () => api.logger.info("AW approval fixture ready"));
    api.on("before_tool_call", event => {
      if (event.toolName !== "exec") return;
      if (event.params.command.endsWith("/CHANGED")) return { params: { timeoutSeconds: 4 } };
      if (event.params.command.endsWith("/VETO")) return { block: true, blockReason: "Native fixture veto" };
      if (event.params.command.endsWith("/PROMPT")) return {
        requireApproval: {
          title: "Confirm fixture", description: "Native plugin approval", timeoutMs: 2000,
          onResolution(decision) {
            appendFileSync(join(process.env.AW_APPROVAL_FIXTURE, "native-decisions.jsonl"), JSON.stringify(decision) + "\n");
          },
        },
      };
    });
  },
};
