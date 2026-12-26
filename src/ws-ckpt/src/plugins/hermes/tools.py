"""Agent-facing tools for the ws-ckpt Hermes plugin.

Tool surface mirrors the OpenClaw plugin (`ws-ckpt-*`):

  ws-ckpt-config     — view or update plugin/daemon configuration
  ws-ckpt-checkpoint — create a new snapshot
  ws-ckpt-rollback   — rollback to a specific snapshot
  ws-ckpt-list       — list snapshots for the workspace
  ws-ckpt-diff       — show file changes between two snapshots
  ws-ckpt-delete     — delete a snapshot
  ws-ckpt-status     — show workspace checkpoint status
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from typing import Any, Dict, Optional, Tuple

from .config import load_config
from .checkpoint_manager import (
    DEFAULT_TIMEOUT_S,
    checkpoint_message_args,
    cli_option_args,
    cwd_inside_workspace,
    cwd_inside_workspace_reason,
    get_manager,
    init_already_registered,
    is_workspace_path_selector,
    plugin_config_lock,
    status_workspace_not_found,
    strip_ansi,
    workspace_registration_path,
    resolve_workspace_path,
    map_error_to_message,
)


# Cached once per process: ws-ckpt is a system-installed binary, so a path
# lookup at first call survives the rest of the session.
_ws_ckpt_available: Optional[bool] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_NO_WORKSPACE_MSG = "No workspace configured. Tell me the workspace path and I'll set it up."


def _require_workspace() -> Tuple[str, Optional[str]]:
    """Resolve and validate workspace. Returns (workspace, None) or ("", error_json)."""
    ws = get_manager().config.workspace
    if not ws:
        return "", _err(_NO_WORKSPACE_MSG)
    return ws, None


def _reject_if_cwd_inside_workspace(workspace: str) -> Optional[str]:
    """Return a serialized error response when cwd is inside or path cannot resolve."""
    try:
        inside, cwd = cwd_inside_workspace(workspace)
    except (OSError, RuntimeError, ValueError) as error:
        return _json({
            "success": False,
            "error": f"Refused: cannot resolve workspace path {workspace!r}: {error}",
            "retryable": False,
        })
    if inside:
        return _json({
            "success": False,
            "error": cwd_inside_workspace_reason(cwd, workspace),
            "retryable": False,
        })
    return None


def _resolve_and_check_workspace_cwd(
    workspace: str, *, require_absolute_path_or_id: bool = False
) -> Tuple[str, Optional[str]]:
    """Resolve a workspace selector and refuse when cwd is inside it.

    Bare workspace IDs must be resolved through the daemon before checking
    ``cwd_inside_workspace``; otherwise ``Path(selector).resolve()`` would
    treat the bare ID as a relative path under the current directory and
    bypass the guard.
    """
    try:
        registration_path = resolve_workspace_path(
            workspace, require_absolute_path_or_id=require_absolute_path_or_id
        )
    except ValueError as error:
        return "", _err(str(error))
    rejection = _reject_if_cwd_inside_workspace(registration_path)
    if rejection:
        return "", rejection
    return registration_path, None


def _run_ws_ckpt_cmd(cmd: list) -> Tuple[bool, str]:
    """Execute a ws-ckpt CLI command and return (success, output)."""
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=DEFAULT_TIMEOUT_S,
            env={**os.environ, "WS_CKPT_AGENT_NAME": "hermes"},
        )
        return result.returncode == 0, result.stdout.strip() or result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, f"Command timed out ({DEFAULT_TIMEOUT_S}s)"
    except FileNotFoundError:
        return False, "ws-ckpt not found. Is it installed and in PATH?"
    except Exception as e:
        return False, str(e)


# Schema version the plugin understands. ws-ckpt --format json carries this
# tag; mismatch means a daemon bump and the plugin should NOT re-interpret.
_POLICY_JSON_SCHEMA = "ws-ckpt-policy/v1"


def _parse_workspace_policy_json(stdout: str) -> Dict[str, Any]:
    """Parse `ws-ckpt config -w <ws> --format json` stdout.

    Returns one of:
        {"kind": "parse-error", "reason": str}
        {"kind": "disabled"}              ← daemon pre-computed is_disabled=true
        {"kind": "count",    "num": int}
        {"kind": "age",      "duration": str}

    Mirrors the openclaw discriminated union (config.ts WorkspaceCleanupParsed)
    so display logic can tell a real "disabled" from a parse failure —
    treating a parse miss as "disabled" was openclaw's original bug.
    """
    try:
        doc = json.loads(stdout)
    except json.JSONDecodeError as e:
        return {"kind": "parse-error", "reason": f"not valid JSON: {e}"}
    if not isinstance(doc, dict):
        return {"kind": "parse-error", "reason": "JSON root is not an object"}
    if doc.get("schema") != _POLICY_JSON_SCHEMA:
        return {
            "kind": "parse-error",
            "reason": f"unknown schema: {doc.get('schema')!r} (expected {_POLICY_JSON_SCHEMA!r})",
        }
    eff = doc.get("effective")
    if not isinstance(eff, dict):
        return {"kind": "parse-error", "reason": "missing `effective`"}
    # Trust daemon's pre-computed is_disabled (covers auto_cleanup=false AND
    # Count(0) / Age{secs:0}); re-deriving consumer-side is what bit openclaw.
    if eff.get("is_disabled") is True:
        return {"kind": "disabled"}
    keep = eff.get("auto_cleanup_keep")
    if not isinstance(keep, dict):
        return {"kind": "parse-error", "reason": "missing `effective.auto_cleanup_keep`"}
    mode = keep.get("mode")
    if mode == "count":
        n = keep.get("count")
        # bool is a subclass of int in Python — exclude explicitly so {"count": true} doesn't slip through.
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            return {"kind": "parse-error", "reason": f"`count` must be a non-negative int, got {n!r}"}
        return {"kind": "count", "num": n}
    if mode == "age":
        raw = keep.get("raw")
        if not isinstance(raw, str):
            return {"kind": "parse-error", "reason": "`raw` is not a string"}
        return {"kind": "age", "duration": raw}
    return {"kind": "parse-error", "reason": f"unknown auto_cleanup_keep.mode: {mode!r}"}


def _cleanup_update_status(stdout: str, key: str) -> str:
    """Describe the effective policy after a successful retention update."""
    policy = _parse_workspace_policy_json(stdout)
    if policy["kind"] == "disabled":
        return "disabled"
    if key == "maxSnapshotsNum":
        if policy["kind"] == "count" and policy["num"] > 0:
            return "enabled"
        return "status unknown"
    if policy["kind"] == "age" and re.search(r"[1-9]", policy["duration"]):
        return "enabled"
    return "status unknown"


def _render_workspace_policy(stdout: str, ws: str) -> list:
    """Render a parsed JSON policy as human-readable lines for `view`.

    A parse failure is reported explicitly, never silently rendered as
    "auto-cleanup disabled" (openclaw's original bug).
    """
    parsed = _parse_workspace_policy_json(stdout)
    kind = parsed["kind"]
    if kind == "parse-error":
        return [
            f"  (daemon response did not match expected schema: {parsed['reason']}; "
            f"raw stdout follows)",
            stdout,
        ]
    if kind == "disabled":
        return [
            "  maxSnapshotsNum:      not set - auto-cleanup disabled",
            "  maxSnapshotsDuration: not set - auto-cleanup disabled",
        ]
    if kind == "count":
        return [
            f"  maxSnapshotsNum:      {parsed['num']}",
            "  maxSnapshotsDuration: not set",
        ]
    # kind == "age"
    return [
        "  maxSnapshotsNum:      not set",
        f"  maxSnapshotsDuration: {parsed['duration']}",
    ]


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _ok(output: str) -> str:
    return _json({"success": True, "output": output})


def _err(msg: str) -> str:
    return _json({"success": False, "error": msg})


# ---------------------------------------------------------------------------
# Runtime gate
# ---------------------------------------------------------------------------


def check_ws_ckpt_available() -> bool:
    """Return True when ws-ckpt CLI is on PATH.

    Hermes' registry caches check_fn results for 30s, but we cache for the
    full process lifetime: ws-ckpt is a system-installed binary and a PATH
    lookup is enough — no need to fork `ws-ckpt --version` on every gate.
    """
    global _ws_ckpt_available
    if _ws_ckpt_available is None:
        _ws_ckpt_available = shutil.which("ws-ckpt") is not None
    return _ws_ckpt_available


# ---------------------------------------------------------------------------
# Schemas (OpenAI Function Calling format)
# ---------------------------------------------------------------------------

WS_CKPT_CONFIG_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-config",
    "description": (
        "View or update ws-ckpt configuration. "
        "Configurable keys: "
        "autoCheckpoint (whether to auto-snapshot at the end of each conversation turn), "
        "workspace (default workspace absolute path or registered ID; "
        "used by every command without -w. "
        "If the path is a symlink, use the link itself — do NOT replace it with the "
        "resolved real path; the daemon registers and matches by the exact string you pass), "
        "cronSchedules (scheduled cron snapshots using standard 5-field cron expressions; "
        "value format: 'add \"CRON_EXPR\"', 'remove \"CRON_EXPR\"', or 'set [\"CRON_EXPR\"]'; "
        "operates on the current workspace; "
        "if the user's scheduling intent cannot be exactly expressed as a cron expression, "
        "do NOT write an approximate/degraded schedule — present the closest option and await confirmation), "
        "maxSnapshotsNum (number of snapshots to keep when auto-cleanup is by count), "
        "maxSnapshotsDuration (duration to keep when auto-cleanup is by time, e.g. \"7d\"/\"24h\"). "
        "Only update the specific key requested by the user."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": 'Action to perform: "view" (default) or "update"',
            },
            "key": {
                "type": "string",
                "description": (
                    "Config key to update: autoCheckpoint, workspace, "
                    "cronSchedules, maxSnapshotsNum, maxSnapshotsDuration"
                ),
            },
            "value": {
                "type": "string",
                "description": (
                    "New value as a string. Formats: "
                    "autoCheckpoint = \"true\"/\"false\"; "
                    "workspace = absolute path or registered ID; "
                    "cronSchedules = 'add \"CRON_EXPR\"' / 'remove \"CRON_EXPR\"' / 'set [\"CRON_EXPR\"]'; "
                    "maxSnapshotsNum = positive integer (or \"unset\" to restore inherit-global); "
                    "maxSnapshotsDuration = e.g. \"7d\"/\"24h\" (or \"unset\" to restore inherit-global)."
                ),
            },
        },
        "additionalProperties": False,
    },
}

WS_CKPT_CHECKPOINT_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-checkpoint",
    "description": (
        "Create a checkpoint of the default or specified workspace. Use this "
        "to save the current state before making significant changes, so you "
        "can rollback if needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "Required: caller-provided snapshot identifier",
            },
            "message": {
                "type": "string",
                "description": "Optional message describing the checkpoint",
            },
            "workspace": {
                "type": "string",
                "description": (
                    "Optional: workspace absolute path. Defaults to the "
                    "configured workspace. If the path is a symlink, use the "
                    "link itself — do NOT replace it with the resolved real path."
                ),
            },
        },
        "required": ["id"],
        "additionalProperties": False,
    },
}

WS_CKPT_ROLLBACK_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-rollback",
    "description": (
        "Preview or roll back the workspace to a specific checkpoint or N ancestors back. "
        "Set preview=true to inspect file changes without modifying the workspace. "
        "Use ws-ckpt-list first to see available snapshots."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": (
                    "Snapshot id to roll back to (mutually exclusive with "
                    "num_ancestors)."
                ),
            },
            "num_ancestors": {
                "type": "integer",
                "description": (
                    "Number of checkpoints to walk back along the parent chain "
                    "(>=1, mutually exclusive with target). "
                    "1 = the latest checkpoint (HEAD), discarding changes made after it; "
                    "2 = the checkpoint before it. Every checkpoint in the chain counts, "
                    "including manual ones. Undoing the last N turns needs N+1 only when "
                    "autoCheckpoint created exactly one checkpoint at the end of each turn "
                    "and no other checkpoint was created in between; otherwise pass a "
                    "verified target instead."
                ),
            },
            "workspace": {
                "type": "string",
                "description": (
                    "Optional: workspace absolute path. Defaults to the "
                    "configured workspace. If the path is a symlink, use the "
                    "link itself — do NOT replace it with the resolved real path."
                ),
            },
            "preview": {
                "type": "boolean",
                "description": (
                    "Optional: preview the file changes without modifying the workspace."
                ),
            },
        },
        "additionalProperties": False,
    },
}

WS_CKPT_LIST_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-list",
    "description": (
        "List workspace snapshots, oldest first by default. Set reverse to true to "
        "list the newest snapshots first. For large histories, prefer a bounded "
        "first page with limit (for example 20). Copy next_cursor unchanged into a "
        "continuation request when more results are needed; repeat the same reverse "
        "value on every continuation request and stop only when next_cursor is null, "
        "even if a page is short or empty. Paged results contain snapshots and "
        "next_cursor; preserve detail and omitted_fields markers on summary entries. "
        "Without limit or cursor, return the existing complete table in output."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10000,
                "description": "Maximum snapshots in one page; the byte budget may shorten it.",
            },
            "cursor": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Opaque next_cursor from the same workspace and direction. Pass "
                    "unchanged with the same reverse value. Without limit, use the "
                    "CLI default page size of 1000."
                ),
            },
            "reverse": {
                "type": "boolean",
                "description": (
                    "Optional: list newest snapshots first when true. Defaults to "
                    "false (oldest first). Repeat this value on every continuation "
                    "request; changing or omitting it with an existing cursor is an error."
                ),
            },
        },
        "additionalProperties": False,
    },
}

WS_CKPT_DIFF_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-diff",
    "description": (
        "Compare file changes between two snapshots, or between a snapshot "
        "and the current workspace state. Omit 'to' to diff against the "
        "current workspace. Always display the FULL untruncated result to "
        "the user. Do NOT re-interpret or contradict the tool output."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "from": {
                "type": "string",
                "description": "Source snapshot id",
            },
            "to": {
                "type": "string",
                "description": (
                    "Target snapshot id or name. Omit to diff against current workspace state."
                ),
            },
        },
        "required": ["from"],
        "additionalProperties": False,
    },
}

WS_CKPT_DELETE_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-delete",
    "description": (
        "Delete a specific snapshot. Use ws-ckpt-list to see available "
        "snapshots before deleting."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "snapshot": {
                "type": "string",
                "description": "Required: snapshot ID to delete",
            },
            "workspace": {
                "type": "string",
                "description": (
                    "Optional: workspace absolute path. Defaults to the "
                    "configured workspace. If the path is a symlink, use the "
                    "link itself — do NOT replace it with the resolved real path."
                ),
            },
        },
        "required": ["snapshot"],
        "additionalProperties": False,
    },
}

WS_CKPT_STATUS_SCHEMA: Dict[str, Any] = {
    "name": "ws-ckpt-status",
    "description": (
        "Show ws-ckpt service status and workspace information. Returns the "
        "complete status from ws-ckpt daemon — no additional CLI or exec "
        "verification needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def handle_ws_ckpt_config(args: Dict[str, Any], **_kwargs) -> str:
    """Handle ws-ckpt-config tool call.

    view  → print plugin config + transparently dump
        `ws-ckpt config -w <workspace>` stdout (3-column effective/local/global view).
    update autoCheckpoint / workspace / cronSchedules → save plugin
        settings in ~/.hermes/config.yaml and activate them in this process.
    update maxSnapshotsNum / maxSnapshotsDuration → shell out to
        `ws-ckpt config -w <workspace> --format json --enable-auto-cleanup --auto-cleanup-keep <v>`.

    Scope is **per-workspace** (the workspace this plugin manages): a hermes
    user changing snapshot retention shouldn't accidentally rewrite the
    daemon-wide default that other workspaces / users share. ws-ckpt v0.3.3
    introduced explicit scope flags (`-g` global / `-w` per-ws); this plugin
    always uses `-w`.
    """
    action = args.get("action", "")
    if not isinstance(action, str):
        return _err("'action' must be a string")
    action = (action or "view").strip().lower()

    if action == "view":
        ws, ws_err = _require_workspace()
        cfg = load_config()
        runtime_auto_checkpoint = get_manager().config.auto_checkpoint
        runtime_note = (
            " (disabled at runtime)" if cfg.auto_checkpoint and not runtime_auto_checkpoint else ""
        )
        lines = [
            "Current ws-ckpt plugin configuration:",
            f"  autoCheckpoint: {cfg.auto_checkpoint}",
            f"  autoCheckpointRuntime: {runtime_auto_checkpoint}{runtime_note}",
            f"  workspace:      {ws or cfg.workspace}",
        ]
        if cfg.cron_schedules:
            lines.append("  cronSchedules:")
            for expr in cfg.cron_schedules:
                lines.append(f"    - {expr}")
        else:
            lines.append("  cronSchedules:  (disabled)")
        if ws_err:
            return _json({
                "success": False,
                "error": _NO_WORKSPACE_MSG,
                "output": "\n".join(lines),
            })
        lines.append("")
        lines.append(f"Workspace policy (from `ws-ckpt config -w {ws} --format json`):")
        # Use `--format json`, not raw daemon text: text isn't a contract,
        # while the JSON schema is versioned and lets us tell parse-error
        # from a real "disabled" (the openclaw bug we avoid here).
        success, output = _run_ws_ckpt_cmd(
            ["ws-ckpt", "config", *cli_option_args("-w", ws), "--format", "json"]
        )
        if not success:
            lines.append(
                f"(failed to query daemon: {map_error_to_message(output or 'no output')})"
            )
            return _ok("\n".join(lines))
        lines.extend(_render_workspace_policy(output, ws))
        return _ok("\n".join(lines))

    if action not in ("update", "set"):
        return _err(f'Unknown action: {action}. Use "view" or "update".')

    key = args.get("key", "")
    if not isinstance(key, str):
        return _err("'key' must be a string")
    key = key.strip()
    value = args.get("value")
    if not key:
        return _err(
            "Usage: ws-ckpt-config update <key> <value>. "
            "Available keys: autoCheckpoint, workspace, "
            "cronSchedules, maxSnapshotsNum, maxSnapshotsDuration."
        )

    # Persist via `ws-ckpt config -w <workspace>` so the change scopes to a
    # per-ws policy.toml override, not the shared daemon-wide default.
    if key in ("maxSnapshotsNum", "maxSnapshotsDuration"):
        ws, ws_err = _require_workspace()
        if ws_err:
            return ws_err

        if value is None:
            return _err(
                f"{key} requires a value (or \"unset\" to restore inherit-global)"
            )
        value = str(value).strip()

        if value == "unset":
            # unset = restore default (delete policy.toml) so admin's later global toggle wins.
            success, output = _run_ws_ckpt_cmd(
                ["ws-ckpt", "config", *cli_option_args("-w", ws), "--reset"]
            )
            if not success:
                return _err(
                    f"Failed to reset workspace policy for {ws}: {map_error_to_message(output)}"
                )
            return _ok(
                f"Cleared: {key} unset — workspace {ws} now inherits global auto-cleanup."
            )

        if key == "maxSnapshotsNum":
            try:
                # int() also accepts underscore separators and Unicode decimal
                # digits. Tool input is a decimal integer string, not a Python
                # literal, so validate the complete spelling before conversion.
                if not re.fullmatch(r"\+?[0-9]+", value):
                    raise ValueError
                num = int(value)
                if num < 1:
                    raise ValueError
            except ValueError:
                return _err("maxSnapshotsNum must be a positive integer")
            keep = str(num)
        else:
            # The CLI interprets a unitless integer as a snapshot count.
            if re.fullmatch(r"\+?[0-9]+", value):
                return _err(
                    "maxSnapshotsDuration requires a duration unit (s/m/h/d/w), "
                    "e.g. 7d. Use maxSnapshotsNum for a snapshot count."
                )
            keep = value

        success, output = _run_ws_ckpt_cmd(
            [
                "ws-ckpt",
                "config",
                *cli_option_args("-w", ws),
                "--format",
                "json",
                "--enable-auto-cleanup",
                *cli_option_args("--auto-cleanup-keep", keep),
            ]
        )
        if not success:
            return _err(
                f"Failed to configure workspace {ws}: {map_error_to_message(output)}"
            )

        status = _cleanup_update_status(output, key)
        return _ok(
            f"Updated workspace policy for {ws}: {key} = {keep} "
            f"(auto-cleanup {status}, keep {keep})"
        )

    # All plugin keys share one YAML mapping. Serialize from the first
    # read through activation, including any migration of installed jobs.
    # Run post-save daemon status/init checks outside plugin_config_lock so
    # concurrent session hooks and config updates are not stalled behind them.
    with plugin_config_lock:
        response, init_target = _update_plugin_config(key, value)
    if init_target is None:
        return response
    mgr, selector, resolved_workspace, msg, warnings = init_target
    init_warning = _init_workspace_warning(mgr, selector, resolved_workspace)
    if init_warning:
        warnings = [init_warning, *warnings]
    if warnings:
        msg += "\n\n" + "\n".join(warnings)
    return _ok(msg)


def _update_plugin_config(
    key: str, value: Any
) -> Tuple[str, Optional[Tuple[Any, str, str, str, list]]]:
    if key == "autoCheckpoint":
        if value is None:
            return _err('autoCheckpoint requires a value: "true" or "false"'), None
        normalized = str(value).strip().lower()
        # LLM tool callers and shell users emit a wide vocabulary; accept the
        # common bool aliases instead of failing silently for anyone who didn't
        # read stderr. Canonical form remains "true"/"false" in tool descriptions.
        if normalized in ("true", "1", "yes", "on", "enabled"):
            coerced = True
        elif normalized in ("false", "0", "no", "off", "disabled"):
            coerced = False
        else:
            return _err(f'autoCheckpoint must be "true" or "false" (got "{value}")'), None
        if coerced:
            workspace, ws_err = _require_workspace()
            if ws_err:
                return ws_err, None
            _, rejection = _resolve_and_check_workspace_cwd(workspace)
            if rejection:
                return rejection, None
        err = _persist_plugin_yaml(autoCheckpoint=coerced)
        if err:
            return _err(f"Failed to persist config: {err}"), None
        get_manager().set_auto_checkpoint(coerced)
        return _ok(f"Config updated: autoCheckpoint = {coerced}"), None

    if key == "workspace":
        if value is None:
            return _err("workspace requires a path value"), None
        if not isinstance(value, str):
            return _err("workspace must be a string path"), None
        new_path = value.strip()
        if not new_path:
            return _err("workspace requires a path value"), None
        if "\n" in new_path or "\r" in new_path:
            # The workspace path is interpolated into crontab lines; a
            # line break would install everything after it as an
            # independent cron entry (see cron.py _build_cron_line).
            return _err("workspace must be a single-line path without line breaks"), None
        if "\x00" in new_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in new_path):
            return _err("workspace must not contain NUL or control characters"), None
        # Refuse when the session cwd is inside the NEW workspace: ws-ckpt
        # replaces the workspace inode, so every ws-ckpt tool call from this
        # session would then be refused by the same guard — switching the
        # config now would silently point the plugin at a workspace it
        # cannot operate on. Mirrors the autoCheckpoint branch above.
        resolved_workspace, rejection = _resolve_and_check_workspace_cwd(
            new_path, require_absolute_path_or_id=True
        )
        if rejection:
            return rejection, None
        mgr = get_manager()
        old_path = mgr.config.workspace
        from .cron import CrontabManager
        cron_map = mgr.config.cron_schedules
        err = _persist_plugin_yaml(workspace=new_path, cronSchedules=cron_map)
        if err:
            return _err(f"Failed to persist config: {err}"), None
        mgr.set_workspace(new_path)
        warnings = CrontabManager.migrate(old_path, new_path, cron_map)
        msg = f"Config updated: workspace = {new_path}"
        return "", (mgr, new_path, resolved_workspace, msg, warnings)

    if key == "cronSchedules":
        if value is None:
            return _err(
                'cronSchedules requires a value. '
                'Use: add "EXPR", remove "EXPR", or set \'["EXPR"]\''
            ), None
        from .cron import STALE_CRON_WARNING, CrontabManager, parse_schedules_update
        mgr = get_manager()
        ws = mgr.config.workspace
        if not ws:
            return _err(_NO_WORKSPACE_MSG), None
        current = list(mgr.config.cron_schedules)
        new_schedules, err_msg = parse_schedules_update(str(value), current)
        if err_msg:
            return _err(err_msg), None
        err = _persist_plugin_yaml(cronSchedules=new_schedules)
        if err:
            return _err(f"Failed to persist config: {err}"), None
        mgr.config.cron_schedules = new_schedules
        cron_note = ""
        CrontabManager.clear_last_lock_error()
        if not CrontabManager.sync_with_retry(ws, new_schedules):
            lock_err = CrontabManager.last_lock_error()
            reason = (
                f"due to cron lock failure: {lock_err.message}"
                if lock_err is not None
                else "after 3 attempts."
            )
            cron_note = (
                f"\n\nWARNING: Failed to sync crontab {reason} "
                f"Config saved. {STALE_CRON_WARNING}"
            )
            if not new_schedules:
                cron_note += " Session start does not retry removal when no schedules are configured."
            elif lock_err is None:
                cron_note += " Apply the new schedules at the next session start or with a manual retry."
        return _ok(
            f"cronSchedules updated: {new_schedules or '(disabled)'}"
            + cron_note
        ), None

    return _err(
        f"Unknown config key: {key}. Available: autoCheckpoint, "
        "workspace, cronSchedules, maxSnapshotsNum, maxSnapshotsDuration."
    ), None


def _init_workspace_warning(
    mgr: Any, selector: str, resolved_workspace: str
) -> Optional[str]:
    """Verify workspace status first, falling back to init only on WorkspaceNotFound."""
    status_output = mgr.status_workspace(workspace=selector)
    if status_output.exit_code == 0:
        return None
    if is_workspace_path_selector(selector) and status_workspace_not_found(status_output):
        init_output = mgr.init_workspace(workspace=resolved_workspace)
        if init_output.exit_code == 0 or init_already_registered(init_output):
            return None
        reason = (
            strip_ansi(init_output.stderr).strip()
            or strip_ansi(init_output.stdout).strip()
            or f"ws-ckpt init exited with code {init_output.exit_code}"
        )
        sep = "" if reason[-1] in ".!?" else "."
        retry_cmd = shlex.join(
            ["ws-ckpt", "init", *cli_option_args("--workspace", resolved_workspace)]
        )
        return (
            f"WARNING: Failed to initialize workspace {resolved_workspace}: {reason}{sep} "
            "Config saved, but checkpoint operations may fail until initialized. "
            f"Run `{retry_cmd}` to retry."
        )
    reason = (
        strip_ansi(status_output.stderr).strip()
        or strip_ansi(status_output.stdout).strip()
        or f"ws-ckpt status exited with code {status_output.exit_code}"
    )
    sep = "" if reason[-1] in ".!?" else "."
    return (
        f"WARNING: Failed to verify workspace {selector}: {reason}{sep} "
        "Config saved, but checkpoint operations may fail until the workspace is healthy."
    )


def _persist_plugin_yaml(**fields: Any) -> str:
    """Write ``plugins.ws-ckpt.<key> = value`` into ~/.hermes/config.yaml.

    Returns an error message on failure, empty string on success.
    Refuses to write when the Hermes installation is managed.
    """
    try:
        from hermes_cli.config import (
            is_managed,
            load_config as hermes_load_config,
            save_config,
        )
    except Exception as e:
        return f"hermes_cli not available: {e}"

    if is_managed():
        return "Hermes installation is managed; config.yaml is read-only"

    try:
        cfg = hermes_load_config()
    except Exception as e:
        return f"failed to load hermes config: {e}"

    plugins = cfg.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        return "plugins section in config.yaml is not a mapping"
    ws_ckpt = plugins.setdefault("ws-ckpt", {})
    if not isinstance(ws_ckpt, dict):
        return "plugins.ws-ckpt section in config.yaml is not a mapping"
    for k, v in fields.items():
        ws_ckpt[k] = v

    try:
        save_config(cfg)
    except Exception as e:
        return f"failed to save config.yaml: {e}"
    return ""


def _resolve_workspace(args: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """Resolve workspace from args (explicit override) or config (fallback)."""
    explicit = args.get("workspace", "")
    if not isinstance(explicit, str):
        return "", _err("'workspace' must be a string")
    explicit = explicit.strip()
    if explicit:
        return explicit, None
    return _require_workspace()


def handle_ws_ckpt_checkpoint(args: Dict[str, Any], **_kwargs) -> str:
    """Handle ws-ckpt-checkpoint tool call."""
    snapshot_id = args.get("id", "")
    if not isinstance(snapshot_id, str):
        return _err("'id' must be a string")
    snapshot_id = snapshot_id.strip()
    if not snapshot_id:
        return _err("'id' is required")

    message = args.get("message", "")
    if not isinstance(message, str):
        return _err("'message' must be a string")
    message = message.strip() or "manual checkpoint"

    workspace, ws_err = _resolve_workspace(args)
    if ws_err:
        return ws_err
    _, rejection = _resolve_and_check_workspace_cwd(workspace)
    if rejection:
        return rejection

    cmd = [
        "ws-ckpt",
        "checkpoint",
        *cli_option_args("-w", workspace),
        *cli_option_args("-s", snapshot_id),
        *checkpoint_message_args(message),
    ]
    success, output = _run_ws_ckpt_cmd(cmd)
    return _ok(output) if success else _err(map_error_to_message(output))


def handle_ws_ckpt_rollback(
    args: Dict[str, Any], session_id: str = "", **_kwargs: Any
) -> str:
    """Handle ws-ckpt-rollback tool call."""
    target = args.get("target", "")
    if not isinstance(target, str):
        return _err("'target' must be a string")
    target = target.strip()
    num_ancestors = args.get("num_ancestors")
    preview_arg = args.get("preview", False)
    if isinstance(preview_arg, str):
        # Tool callers serialize booleans too; an unrecognised spelling must
        # not fall through to False, because False performs the rollback the
        # caller asked only to preview.
        normalized = preview_arg.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            preview_arg = True
        elif normalized in ("false", "0", "no", "off"):
            preview_arg = False
        else:
            return _err("'preview' must be a boolean")
    if not isinstance(preview_arg, bool):
        return _err("'preview' must be a boolean")
    preview = preview_arg

    if target and num_ancestors is not None:
        return _err("'target' and 'num_ancestors' are mutually exclusive")
    if not target and num_ancestors is None:
        return _err("either 'target' or 'num_ancestors' is required")
    if num_ancestors is not None:
        # JSON Schema `integer` admits 2.0 and 2e0, which json.loads yields as
        # float; accept those like the OpenClaw host does, reject 2.9/bool/str.
        if isinstance(num_ancestors, float) and num_ancestors.is_integer():
            num_ancestors = int(num_ancestors)
        if (
            isinstance(num_ancestors, bool)
            or not isinstance(num_ancestors, int)
            or num_ancestors < 1
        ):
            return _err("'num_ancestors' must be an integer >= 1")

    workspace, ws_err = _resolve_workspace(args)
    if ws_err:
        return ws_err
    registration = None
    if not preview:
        registration_path, rejection = _resolve_and_check_workspace_cwd(workspace)
        if rejection:
            return rejection
        registration = workspace_registration_path(registration_path)

    if num_ancestors is not None:
        cmd = [
            "ws-ckpt",
            "rollback",
            *cli_option_args("-w", workspace),
            "-n",
            str(num_ancestors),
        ]
    else:
        cmd = [
            "ws-ckpt",
            "rollback",
            *cli_option_args("-w", workspace),
            *cli_option_args("-s", target),
        ]
    if preview:
        cmd.append("--preview")
    success, output = _run_ws_ckpt_cmd(cmd)
    if success and registration is not None:
        get_manager().remember_rollback(registration, session_id)
    return _ok(output) if success else _err(map_error_to_message(output))


def handle_ws_ckpt_list(args: Dict[str, Any], **_kwargs) -> str:
    """Return a complete table by default, or exactly one explicitly requested page."""
    paged = "limit" in args or "cursor" in args
    # Presence is significant: null must not silently request a full listing.
    if "limit" in args:
        limit = args["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            return _err("'limit' must be an integer from 1 to 10000")
    if "cursor" in args:
        cursor = args["cursor"]
        if not isinstance(cursor, str) or not cursor:
            return _err("'cursor' must be a non-empty string")
    if "reverse" in args and not isinstance(args["reverse"], bool):
        return _err("'reverse' must be a boolean")

    workspace, ws_err = _require_workspace()
    if ws_err:
        return ws_err
    cmd = [
        "ws-ckpt",
        "list",
        *cli_option_args("-w", workspace),
        "--format",
        "json" if paged else "table",
    ]
    if args.get("reverse") is True:
        cmd.append("--reverse")
    if "limit" in args:
        cmd.extend(["--limit", str(args["limit"])])
    if "cursor" in args:
        cmd.extend(cli_option_args("--cursor", args["cursor"]))
    success, output = _run_ws_ckpt_cmd(cmd)
    if not success:
        return _err(map_error_to_message(output))
    if not paged:
        return _ok(output)

    try:
        page = json.loads(output)
    except json.JSONDecodeError as exc:
        return _err(f"Invalid snapshot page JSON: {exc}")
    if not isinstance(page, dict):
        return _err("Invalid snapshot page: JSON root must be an object")
    snapshots = page.get("snapshots")
    if not isinstance(snapshots, list) or not all(isinstance(item, dict) for item in snapshots):
        return _err("Invalid snapshot page: 'snapshots' must be an array of objects")
    if "next_cursor" not in page:
        return _err("Invalid snapshot page: missing 'next_cursor'")
    next_cursor = page["next_cursor"]
    if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor):
        return _err("Invalid snapshot page: 'next_cursor' must be null or a non-empty string")
    # Snapshot objects belong to the daemon contract, including summary and
    # extension fields. Only the top-level Hermes response is projected here.
    return _json({"success": True, "snapshots": snapshots, "next_cursor": next_cursor})


def handle_ws_ckpt_diff(args: Dict[str, Any], **_kwargs) -> str:
    """Handle ws-ckpt-diff tool call."""
    from_id = args.get("from", "")
    if not isinstance(from_id, str):
        return _err("'from' must be a string")
    from_id = from_id.strip()
    to_id = args.get("to", "")
    if not isinstance(to_id, str):
        return _err("'to' must be a string")
    to_id = to_id.strip()
    if not from_id:
        return _err("'from' is required")

    workspace, ws_err = _require_workspace()
    if ws_err:
        return ws_err
    cmd = [
        "ws-ckpt",
        "diff",
        *cli_option_args("-w", workspace),
        *cli_option_args("--from", from_id),
    ]
    if to_id:
        cmd.extend(cli_option_args("--to", to_id))
    success, output = _run_ws_ckpt_cmd(cmd)
    return _ok(output) if success else _err(map_error_to_message(output))


def handle_ws_ckpt_delete(args: Dict[str, Any], **_kwargs) -> str:
    """Handle ws-ckpt-delete tool call."""
    snapshot = args.get("snapshot", "")
    if not isinstance(snapshot, str):
        return _err("'snapshot' must be a string")
    snapshot = snapshot.strip()
    if not snapshot:
        return _err("'snapshot' is required")

    workspace, ws_err = _resolve_workspace(args)
    if ws_err:
        return ws_err
    cmd = [
        "ws-ckpt",
        "delete",
        *cli_option_args("-s", snapshot),
        *cli_option_args("-w", workspace),
        "--force",
    ]
    success, output = _run_ws_ckpt_cmd(cmd)
    return _ok(output) if success else _err(map_error_to_message(output))


def handle_ws_ckpt_status(args: Dict[str, Any], **_kwargs) -> str:
    """Handle ws-ckpt-status tool call."""
    workspace, ws_err = _require_workspace()
    if ws_err:
        return ws_err
    cmd = ["ws-ckpt", "status", *cli_option_args("-w", workspace), "--format", "table"]
    success, output = _run_ws_ckpt_cmd(cmd)
    return _ok(output) if success else _err(map_error_to_message(output))


# ---------------------------------------------------------------------------
# Export tuple: (name, schema, handler, emoji)
# ---------------------------------------------------------------------------

TOOLS = (
    ("ws-ckpt-config", WS_CKPT_CONFIG_SCHEMA, handle_ws_ckpt_config, "⚙️"),
    ("ws-ckpt-checkpoint", WS_CKPT_CHECKPOINT_SCHEMA, handle_ws_ckpt_checkpoint, "📸"),
    ("ws-ckpt-rollback", WS_CKPT_ROLLBACK_SCHEMA, handle_ws_ckpt_rollback, "⏪"),
    ("ws-ckpt-list", WS_CKPT_LIST_SCHEMA, handle_ws_ckpt_list, "📋"),
    ("ws-ckpt-diff", WS_CKPT_DIFF_SCHEMA, handle_ws_ckpt_diff, "🔀"),
    ("ws-ckpt-delete", WS_CKPT_DELETE_SCHEMA, handle_ws_ckpt_delete, "🗑"),
    ("ws-ckpt-status", WS_CKPT_STATUS_SCHEMA, handle_ws_ckpt_status, "📊"),
)
