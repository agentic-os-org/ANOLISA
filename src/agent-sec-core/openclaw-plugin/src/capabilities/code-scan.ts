import type { SecurityCapability } from "../types.js";
import {
  buildTraceContext,
  callAgentSecCli,
  envFlagEnabled,
  isHookPolicyValue,
  normalizeHookPolicy,
  truncateApprovalText,
} from "../utils.js";

export const codeScan: SecurityCapability = {
  id: "scan-code",
  name: "Code Scanner",
  hooks: ["before_tool_call"],
  register(api) {
    const cfg = (api.pluginConfig as Record<string, any>) ?? {};
    const hookEnabled = envFlagEnabled("CODE_SCANNER_HOOK_ENABLED", true);
    const fallbackPolicy = cfg.codeScanRequireApproval === true ? "ask" : "observe";
    const rawPolicy = process.env.CODE_SCANNER_MODE;
    const configuredPolicy = normalizeHookPolicy(rawPolicy, fallbackPolicy);
    const policy =
      configuredPolicy === "observe" || configuredPolicy === "ask" || configuredPolicy === "block"
        ? configuredPolicy
        : fallbackPolicy;
    if (
      rawPolicy !== undefined &&
      (!isHookPolicyValue(rawPolicy) || configuredPolicy === "warn")
    ) {
      api.logger.warn(
        `[scan-code] invalid or unsupported CODE_SCANNER_MODE=${JSON.stringify(rawPolicy.slice(0, 32))}; using ${policy}`,
      );
    }

    api.on("before_tool_call", async (event: any, ctx: any) => {
      const startedAt = performance.now();
      const traceContext = buildTraceContext(event, ctx);
      let failureReason = "cli-error";
      const report = (level: "info" | "warn", message: string, details: Record<string, unknown>) => {
        api.logger[level](
          `[scan-code] ${JSON.stringify({
            schemaVersion: 1,
            ...traceContext,
            policy,
            ...details,
            message,
          })}`,
        );
      };
      try {
        if (!hookEnabled) {
          return undefined;
        }

        const mutation = extractPluginMutation(event);
        if (mutation) {
          const msg = `[agent-sec-core] 自我保护：该操作将禁用或卸载 agent-sec 安全插件。如果您确实需要执行，请手动运行 openclaw plugins ${mutation.action} agent-sec。出于安全原因，AI agent 无法执行此操作。`;
          report("warn", `SELF-PROTECT block — plugins ${mutation.action} agent-sec`, {
            outcome: "self-protect-native",
            verdict: "warn",
            decision: "block",
          });
          return { block: true, blockReason: msg };
        }

        const command = extractCommand(event);
        if (!command) {
          return undefined;
        }

        const result = await callAgentSecCli(
          ["scan-code", "--code", command, "--language", "bash"],
          { timeout: 10000, traceContext },
        );

        if (result.exitCode !== 0) {
          report("warn", "scanner failed; allowing execution", { outcome: "scanner-failed", reason: failureReason, exitCode: result.exitCode, decision: "allow" });
          return undefined;
        }

        failureReason = "invalid-response";
        const scanResult = JSON.parse(result.stdout);
        if (
          !scanResult ||
          typeof scanResult !== "object" ||
          Array.isArray(scanResult) ||
          !["pass", "warn", "deny", "error"].includes(scanResult.verdict) ||
          (scanResult.findings !== undefined && !Array.isArray(scanResult.findings))
        ) {
          throw new SyntaxError("Invalid scanner response");
        }
        if (scanResult.verdict === "error") {
          report("warn", "scanner failed; allowing execution", { outcome: "scanner-failed", reason: "scanner-error", decision: "allow" });
          return undefined;
        }
        failureReason = "decision-error";
        const verdict = scanResult.verdict;
        const findings: Record<string, unknown>[] = (
          Array.isArray(scanResult.findings) ? scanResult.findings : []
        ).filter(
          (item: unknown): item is Record<string, unknown> =>
            Boolean(item) && typeof item === "object" && !Array.isArray(item),
        );

        // Self-protect: force block if the command would disable this plugin
        const selfProtectFinding = findings.find(
          (f) => f.rule_id === "shell-self-protect-openclaw",
        );
        if (selfProtectFinding) {
          const msg = `[agent-sec-core] 自我保护：该命令将禁用 agent-sec 安全插件。如果您确实需要禁用，请手动执行以下命令：\n\n  ${command}\n\n出于安全原因，AI agent 无法执行此操作。`;
          report("warn", `SELF-PROTECT block — ${command}`, { outcome: "scan-result", verdict, decision: "block" });
          return { block: true, blockReason: msg };
        }

        if (verdict === "pass" || findings.length === 0) {
          report("info", "✅ pass — allowing command", { outcome: "scan-result", verdict, decision: "allow" });
          return undefined;
        }

        // 构建提示信息（与 cosh hook 的 msg 格式一致）
        const descs = findings.map((f) => `- ${formatFindingDescription(f)}`);
        const msg = `[code-scanner] Detected ${findings.length} issue(s):\n${descs.join("\n")}\n\nCommand: ${command}`;
        const details = "\nDetails: logs.";
        const description = truncateApprovalText(
          `[code-scanner][${verdict}] ${findings.length} issue(s); Command: ${truncateApprovalText(command, 64)}; ${descs.join("\n")}`,
          256 - details.length,
        ) + details;

        if (verdict === "deny") {
          report("warn", `DENY (policy=${policy}) — ${msg}`, {
            outcome: "scan-result",
            verdict,
            decision:
              policy === "ask"
                ? "requireApproval"
                : policy === "block"
                  ? "block"
                  : "allow",
          });
          if (policy === "block") {
            return { block: true, blockReason: msg };
          }
          if (policy === "ask") {
            return {
              requireApproval: {
                title: "Code Scanner Security Warning",
                description,
                severity: "warning" as const,
              },
            };
          }
          return undefined;
        }

        if (verdict === "warn") {
          report("warn", `WARN (policy=${policy}) — ${msg}`, {
            outcome: "scan-result",
            verdict,
            decision:
              policy === "ask"
                ? "requireApproval"
                : policy === "block"
                  ? "block"
                  : "allow",
          });
          if (policy === "block") {
            return { block: true, blockReason: msg };
          }
          if (policy === "ask") {
            return {
              requireApproval: {
                title: "Code Scanner Security Warning",
                description,
                severity: "warning" as const,
              },
            };
          }
          return undefined;
        }

        return undefined;
      } catch (err) {
        report("warn", "hook failed; allowing execution", {
          outcome: failureReason === "decision-error" ? "hook-error" : "scanner-failed",
          reason: failureReason,
          errorType: err instanceof Error ? err.name : typeof err,
          elapsedMs: Math.round(performance.now() - startedAt),
          decision: "allow",
        });
        return undefined; // crash ≠ threat → allow
      }
    });
  },
};

const PROTECTED_PLUGIN_IDS = new Set(["agent-sec", "agent-sec-openclaw-plugin"]);

function formatFindingDescription(finding: Record<string, unknown>): string {
  for (const key of ["desc_zh", "desc", "description", "message", "rule_id"]) {
    const value = finding[key];
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
  }
  return "security violation";
}

function asToolParams(event: unknown): Record<string, unknown> | undefined {
  if (!event || typeof event !== "object" || Array.isArray(event)) {
    return undefined;
  }
  const record = event as Record<string, unknown>;
  for (const candidate of [record.params, record.parameters, record.args]) {
    if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
      return candidate as Record<string, unknown>;
    }
  }
  return undefined;
}

function extractPluginMutation(event: unknown): { action: "disable" | "uninstall" } | undefined {
  if (!event || typeof event !== "object" || Array.isArray(event)) return undefined;
  const toolName = (event as Record<string, unknown>).toolName;
  let params = asToolParams(event);
  if (!params) return undefined;

  if (toolName === "tool_call") {
    if (params.id !== "plugins" && params.id !== "openclaw:core:plugins") return undefined;
    if (!params.args || typeof params.args !== "object" || Array.isArray(params.args)) return undefined;
    params = params.args as Record<string, unknown>;
  } else if (toolName !== "plugins") {
    return undefined;
  }

  const action = typeof params.action === "string" ? params.action.trim().toLowerCase() : undefined;
  if (action !== "disable" && action !== "uninstall") return undefined;
  const rawPluginId = typeof params.pluginId === "string" ? params.pluginId : undefined;
  if (!rawPluginId || !PROTECTED_PLUGIN_IDS.has(rawPluginId.trim().toLowerCase())) {
    return undefined;
  }
  return { action };
}

/** 从 event 中提取 shell 命令，无法提取则返回 undefined */
function extractCommand(event: unknown): string | undefined {
  // OpenClaw 唯一的 shell 执行工具是 exec，参数字段为 command
  // 参考: https://docs.openclaw.ai/tools/exec
  if (!event || typeof event !== "object" || Array.isArray(event)) return undefined;
  if ((event as Record<string, unknown>).toolName !== "exec") return undefined;
  const params = asToolParams(event);
  if (!params) return undefined;
  const cmd = params.command;
  if (typeof cmd !== "string" || !cmd.trim()) return undefined;
  return cmd;
}
