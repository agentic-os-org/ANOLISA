/**
 * Tool registration for the ws-ckpt OpenClaw plugin.
 *
 * registerTools() registers all 7 ws-ckpt tools with the OpenClaw API.
 * Command registration (registerCommand) is intentionally omitted —
 * all capability is exposed exclusively via Tool Calling.
 */

import type { AgentToolResult, OpenClawPluginApi } from "../types-shim.js";
import {
  handleCheckpoint,
  handleRollback,
  handleListCheckpoints,
  handleDelete,
  handleDiff,
  handleStatus,
  handleConfig,
  textToolResult,
} from "./handlers.js";

type ParseResult<T> = { ok: true; value: T } | { ok: false; error: string };

function asParamsObject(params: unknown): Record<string, unknown> | null {
  if (params === undefined) return {};
  if (typeof params !== "object" || params === null || Array.isArray(params)) {
    return null;
  }
  return params as Record<string, unknown>;
}

function invalidParamsError(): AgentToolResult {
  return textToolResult("Invalid tool parameters: expected an object", true);
}

function parseOptionalString(value: unknown, name: string): ParseResult<string | undefined> {
  if (value === undefined) return { ok: true, value: undefined };
  if (typeof value !== "string") {
    return { ok: false, error: `Invalid parameter '${name}': expected a string` };
  }
  return { ok: true, value };
}

function parseOptionalBoolean(value: unknown, name: string): ParseResult<boolean | undefined> {
  if (value === undefined) return { ok: true, value: undefined };
  if (typeof value !== "boolean") {
    return { ok: false, error: `'${name}' must be a boolean` };
  }
  return { ok: true, value };
}

function parseOptionalPositiveInteger(
  value: unknown,
  name: string,
): ParseResult<number | undefined> {
  if (value === undefined) return { ok: true, value: undefined };
  if (typeof value !== "number" || !Number.isInteger(value) || value < 1) {
    return { ok: false, error: `'${name}' must be an integer >= 1` };
  }
  return { ok: true, value };
}

function parseConfigValue(value: unknown, name: string): ParseResult<string | undefined> {
  if (value === undefined) return { ok: true, value: undefined };
  if (typeof value === "string") return { ok: true, value };
  if (typeof value === "boolean") return { ok: true, value: String(value) };
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      return {
        ok: false,
        error: `Invalid parameter '${name}': expected a finite number, string, or boolean`,
      };
    }
    return { ok: true, value: String(value) };
  }
  return {
    ok: false,
    error: `Invalid parameter '${name}': expected a string, number, or boolean`,
  };
}

/**
 * Register all 7 ws-ckpt tools with the OpenClaw plugin API.
 *
 * @param api - Plugin API provided by the OpenClaw runtime.
 */
export function registerTools(api: OpenClawPluginApi): void {
  // --- ws-ckpt-config ---
  api.registerTool(
    {
      name: "ws-ckpt-config",
      description:
        "View or update ws-ckpt configuration. " +
        "Configurable keys: " +
        "autoCheckpoint (whether to auto-snapshot at the end of each conversation turn), " +
        "workspace (default workspace absolute path or registered ID; used by every command without -w. " +
        "If the path is a symlink, use the link itself — do NOT replace it with the " +
        "resolved real path; the daemon registers and matches by the exact string you pass), " +
        "cronSchedules (scheduled cron snapshots using standard 5-field cron expressions; " +
        "value format: 'add \"CRON_EXPR\"', 'remove \"CRON_EXPR\"', or 'set [\"CRON_EXPR\"]'; " +
        "operates on the current workspace; " +
        "if the user's scheduling intent cannot be exactly expressed as a cron expression, " +
        "do NOT write an approximate/degraded schedule — present the closest option and await confirmation), " +
        "maxSnapshotsNum (number of snapshots to keep when auto-cleanup is by count), " +
        "maxSnapshotsDuration (duration to keep when auto-cleanup is by time, e.g. \"7d\"/\"24h\"). " +
        "Only update the specific key requested by the user.",
      parameters: {
        type: "object",
        properties: {
          action: {
            type: "string",
            description: 'Action to perform: "view" (default) or "update"',
          },
          key: {
            type: "string",
            description:
              "Config key to update: autoCheckpoint, workspace, cronSchedules, maxSnapshotsNum, maxSnapshotsDuration",
          },
          value: {
            type: ["string", "number", "boolean"],
            description:
              "New value (string, number, or boolean). Formats: " +
              "autoCheckpoint = \"true\"/\"false\" (or boolean); " +
              "workspace = absolute path or registered ID; " +
              "cronSchedules = 'add \"CRON_EXPR\"' / 'remove \"CRON_EXPR\"' / 'set [\"CRON_EXPR\"]'; " +
              "maxSnapshotsNum = positive integer (or \"unset\" to restore inherit-global); " +
              "maxSnapshotsDuration = e.g. \"7d\"/\"24h\" (or \"unset\" to restore inherit-global).",
          },
        },
      },
      async execute(_toolCallId, params) {
        const obj = asParamsObject(params);
        if (!obj) return invalidParamsError();
        const action = parseOptionalString(obj.action, "action");
        if (!action.ok) return textToolResult(action.error, true);
        const key = parseOptionalString(obj.key, "key");
        if (!key.ok) return textToolResult(key.error, true);
        const value = parseConfigValue(obj.value, "value");
        if (!value.ok) return textToolResult(value.error, true);
        const r = await handleConfig(action.value, key.value, value.value);
        return textToolResult(r.text, r.isError);
      },
    },
    { name: "ws-ckpt-config" },
  );

  // --- ws-ckpt-checkpoint ---
  api.registerTool(
    {
      name: "ws-ckpt-checkpoint",
      description: "Create a checkpoint of the default or specified workspace. Communicates directly with ws-ckpt daemon — no additional CLI verification needed.",
      parameters: {
        type: "object",
        properties: {
          id: {
            type: "string",
            description: "Required: caller-provided snapshot identifier",
          },
          message: {
            type: "string",
            description: "Optional message describing the checkpoint",
          },
          workspace: {
            type: "string",
            description:
              "Optional: workspace absolute path. Defaults to the " +
              "configured workspace. If the path is a symlink, use the " +
              "link itself — do NOT replace it with the resolved real path.",
          },
        },
        required: ["id"],
      },
      async execute(_toolCallId, params) {
        const obj = asParamsObject(params);
        if (!obj) return invalidParamsError();
        const id = parseOptionalString(obj.id, "id");
        if (!id.ok) return textToolResult(id.error, true);
        const message = parseOptionalString(obj.message, "message");
        if (!message.ok) return textToolResult(message.error, true);
        const workspace = parseOptionalString(obj.workspace, "workspace");
        if (!workspace.ok) return textToolResult(workspace.error, true);
        const r = await handleCheckpoint(
          JSON.stringify({ id: id.value, message: message.value, workspace: workspace.value }),
        );
        return textToolResult(r.text, r.isError);
      },
    },
    { name: "ws-ckpt-checkpoint" },
  );

  // --- ws-ckpt-rollback ---
  api.registerTool(
    (context) => ({
      name: "ws-ckpt-rollback",
      description:
        "Preview or roll back the workspace to a previous snapshot or N ancestors back. " +
        "Set preview=true to inspect file changes without modifying the workspace. " +
        "Always call ws-ckpt-list first to confirm the target snapshot id " +
        "exists; never roll back to an id you haven't verified.",
      parameters: {
        type: "object",
        properties: {
          target: {
            type: "string",
            description:
              "Snapshot id to roll back to (mutually exclusive with numAncestors).",
          },
          numAncestors: {
            type: "integer",
            description:
              "Number of checkpoints to walk back along the parent chain " +
              "(>=1, mutually exclusive with target). " +
              "1 = the latest checkpoint (HEAD), discarding changes made after it; " +
              "2 = the checkpoint before it. Every checkpoint in the chain counts, " +
              "including manual ones. Undoing the last N turns needs N+1 only when " +
              "autoCheckpoint created exactly one checkpoint at the end of each turn " +
              "and no other checkpoint was created in between; otherwise pass a " +
              "verified target instead.",
          },
          workspace: {
            type: "string",
            description:
              "Optional: workspace absolute path. Defaults to the " +
              "configured workspace. If the path is a symlink, use the " +
              "link itself — do NOT replace it with the resolved real path.",
          },
          preview: {
            type: "boolean",
            description:
              "Optional: preview the file changes without modifying the workspace.",
          },
        },
      },
      async execute(_toolCallId, params) {
        const obj = asParamsObject(params);
        if (!obj) return invalidParamsError();
        const target = parseOptionalString(obj.target, "target");
        if (!target.ok) return textToolResult(target.error, true);
        const workspace = parseOptionalString(obj.workspace, "workspace");
        if (!workspace.ok) return textToolResult(workspace.error, true);
        const numAncestors = parseOptionalPositiveInteger(obj.numAncestors, "numAncestors");
        if (!numAncestors.ok) return textToolResult(numAncestors.error, true);
        const preview = parseOptionalBoolean(obj.preview, "preview");
        if (!preview.ok) return textToolResult(preview.error, true);
        const r = await handleRollback(
          target.value,
          workspace.value,
          numAncestors.value,
          preview.value,
          context,
        );
        return textToolResult(r.text, r.isError);
      },
    }),
    { name: "ws-ckpt-rollback" },
  );

  // --- ws-ckpt-list ---
  api.registerTool(
    {
      name: "ws-ckpt-list",
      description:
        "List all snapshots managed by ws-ckpt. " +
        "Always display the FULL untruncated table to the user.",
      parameters: { type: "object", properties: {} },
      async execute(_toolCallId, params) {
        if (!asParamsObject(params)) return invalidParamsError();
        const r = await handleListCheckpoints();
        return textToolResult(r.text, r.isError);
      },
    },
    { name: "ws-ckpt-list" },
  );

  // --- ws-ckpt-diff ---
  api.registerTool(
    {
      name: "ws-ckpt-diff",
      description:
        "Compare file changes between two snapshots, or between a snapshot " +
        "and the current workspace state. Omit 'to' to diff against the " +
        "current workspace. Always display the FULL untruncated diff. " +
        "Do NOT re-interpret or contradict the tool output.",
      parameters: {
        type: "object",
        properties: {
          from: {
            type: "string",
            description: "Source snapshot id",
          },
          to: {
            type: "string",
            description:
              "Target snapshot id or name. Omit to diff against current workspace state.",
          },
        },
        required: ["from"],
      },
      async execute(_toolCallId, params) {
        const obj = asParamsObject(params);
        if (!obj) return invalidParamsError();
        const from = parseOptionalString(obj.from, "from");
        if (!from.ok) return textToolResult(from.error, true);
        const to = parseOptionalString(obj.to, "to");
        if (!to.ok) return textToolResult(to.error, true);
        const r = await handleDiff(from.value, to.value);
        return textToolResult(r.text, r.isError);
      },
    },
    { name: "ws-ckpt-diff" },
  );

  // --- ws-ckpt-delete ---
  api.registerTool(
    {
      name: "ws-ckpt-delete",
      description:
        "Delete a snapshot. Confirm the id with ws-ckpt-list first; " +
        "never delete without an explicit user request — " +
        "deletion is permanent and not reversible.",
      parameters: {
        type: "object",
        properties: {
          snapshot: {
            type: "string",
            description: "Required: snapshot id to delete.",
          },
          workspace: {
            type: "string",
            description:
              "Optional: workspace absolute path. Defaults to the " +
              "configured workspace. If the path is a symlink, use the " +
              "link itself — do NOT replace it with the resolved real path.",
          },
        },
        required: ["snapshot"],
      },
      async execute(_toolCallId, params) {
        const obj = asParamsObject(params);
        if (!obj) return invalidParamsError();
        const snapshot = parseOptionalString(obj.snapshot, "snapshot");
        if (!snapshot.ok) return textToolResult(snapshot.error, true);
        const workspace = parseOptionalString(obj.workspace, "workspace");
        if (!workspace.ok) return textToolResult(workspace.error, true);
        const r = await handleDelete(snapshot.value, workspace.value);
        return textToolResult(r.text, r.isError);
      },
    },
    { name: "ws-ckpt-delete" },
  );

  // --- ws-ckpt-status ---
  api.registerTool(
    {
      name: "ws-ckpt-status",
      description:
        "Show ws-ckpt daemon and workspace status — snapshot count, disk " +
        "usage, auto-cleanup policy. Returns complete status from the " +
        "daemon; no extra CLI verification needed.",
      parameters: { type: "object", properties: {} },
      async execute(_toolCallId, params) {
        if (!asParamsObject(params)) return invalidParamsError();
        const r = await handleStatus();
        return textToolResult(r.text, r.isError);
      },
    },
    { name: "ws-ckpt-status" },
  );
}
