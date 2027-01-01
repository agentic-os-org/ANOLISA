"""CLI wrapper and snapshot management for the ws-ckpt Hermes plugin.

Wraps all `ws-ckpt` CLI invocations using subprocess.run.
Each method constructs the appropriate CLI arguments, executes the command,
and returns structured results.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .config import (
    HermesPluginConfig,
    MSG_TRUNCATE_LEN,
    emit_diagnostic,
    load_config,
)

# Allows the daemon's 180 s bounded reclamation plus RPC overhead.
DEFAULT_TIMEOUT_S = 240

_TIMEOUT_ERROR_RE = re.compile(
    r"\b(?:timed\s+out|command\s+timeout|"
    r"timeout\s+(?:occurred|reached|expired|exceeded))\b"
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

WS_CKPT_BIN = "ws-ckpt"


@dataclass
class CommandOutput:
    """Structured output from a CLI invocation."""

    exit_code: int
    stdout: str
    stderr: str


def strip_ansi(text: str) -> str:
    """Strip ANSI CSI escape sequences from CLI output."""
    return _ANSI_ESCAPE_RE.sub("", text)


def is_workspace_path_selector(workspace: str) -> bool:
    """Return True when ``workspace`` is a filesystem path rather than a bare ID."""
    return workspace in (".", "..") or "/" in workspace or "\\" in workspace


def init_already_registered(output: CommandOutput) -> bool:
    """Return True only when the CLI's first diagnostic confirms registration."""
    if output.exit_code == 0:
        return False
    return strip_ansi(output.stderr).startswith("Error [AlreadyInitialized]:")


def status_workspace_not_found(output: CommandOutput) -> bool:
    """Return True only when the CLI's first diagnostic reports WorkspaceNotFound."""
    if output.exit_code == 0:
        return False
    return strip_ansi(output.stderr).startswith("Error [WorkspaceNotFound]:")


@dataclass
class CheckpointResult:
    """Result of a checkpoint creation attempt."""

    success: bool
    message: str
    snapshot: str = ""
    skipped: bool = False
    reason: Optional[str] = None


def cli_option_args(flag: str, value: str) -> List[str]:
    """Attach a leading-dash value to ``flag`` with ``=`` so clap binds it as a value."""
    if value.startswith("-"):
        return [f"{flag}={value}"]
    return [flag, value]


def checkpoint_message_args(message: str) -> List[str]:
    """Keep a leading dash (e.g. a Markdown bullet) out of CLI option parsing."""
    return cli_option_args("--message", message)


_SNAPSHOT_NOT_FOUND_RE = re.compile(
    r"snapshot not found(?: in [^:\r\n]*)?: ([^\r\n]*)", re.IGNORECASE
)


def _is_snapshot_not_found_message(diagnostic: str) -> bool:
    """True when the diagnostic itself says the snapshot was not found."""
    return bool(
        re.search(r"snapshot not found\b", diagnostic, re.IGNORECASE)
        or re.search(r":\s*not found\s*$", diagnostic, re.IGNORECASE)
    )


def map_error_to_message(stderr: str, context: Optional[Dict[str, Any]] = None) -> str:
    """Map CLI stderr to a user-friendly error message.

    Follows the OpenClaw mapErrorToLLMMessage pattern.
    """
    ctx_str = ""
    if context:
        ctx_str = f" (context: {json.dumps(context)})"

    diagnostic = re.sub(r"\x1b\[[0-9;]*m", "", stderr)
    lowered = diagnostic.lower()

    # A filename may itself contain words such as "timeout" or "active write".
    if "cannot be represented as utf-8" in lowered:
        return (
            "A workspace path cannot be represented as UTF-8. "
            "This is NOT retryable until the filename is fixed. "
            "Use a valid UTF-8 name for the affected file or directory. "
            "The operation and escaped path token are shown in this diagnostic:\n"
            f"{diagnostic.strip()}{ctx_str}"
        )

    # Typed or structured NotFound errors take priority over generic substring
    # heuristics: snapshot IDs and workspace paths may contain words like
    # "active write", "already exists", "snapshot", or " timeout ". A typed
    # WorkspaceNotFound wins over untyped snapshot patterns because the path
    # itself may contain "snapshot not found: ...". Strip only the diagnostic
    # separator through the regex and let [^\r\n]* drop line endings.
    if "[workspacenotfound]" in lowered:
        return f"Workspace not found.{ctx_str}"
    snapshot_match = _SNAPSHOT_NOT_FOUND_RE.search(diagnostic)
    if "[snapshotnotfound]" in lowered:
        if snapshot_match is not None:
            snapshot_id = snapshot_match.group(1)
            if snapshot_id:
                return f"Snapshot '{snapshot_id}' not found.{ctx_str}"
            return f"Snapshot not found.{ctx_str}"
        if _is_snapshot_not_found_message(diagnostic):
            return f"Snapshot not found.{ctx_str}"
        # Other typed SnapshotNotFound variants (ambiguous prefix, missing
        # subvolume, multiple workspaces, broken lineage) keep their actionable
        # diagnostic instead of collapsing to a generic not-found message.
        return f"{diagnostic.strip()}{ctx_str}"
    if snapshot_match is not None:
        snapshot_id = snapshot_match.group(1)
        if snapshot_id:
            return f"Snapshot '{snapshot_id}' not found.{ctx_str}"
        return f"Snapshot not found.{ctx_str}"
    if re.search(r"workspace not found:", diagnostic, re.IGNORECASE):
        return f"Workspace not found.{ctx_str}"

    # CLI environment issues take priority over generic "not found" (snapshot)
    if "binary not found" in lowered or "not found on path" in lowered:
        return f"ws-ckpt CLI not found on PATH.{ctx_str}"
    if "already exists" in lowered:
        return f"Snapshot already exists in this workspace. Use a different ID.{ctx_str}"
    if "active write" in lowered or "write operations" in lowered:
        return f"Workspace has active write operations. Wait a moment and retry.{ctx_str}"
    if "insufficient" in lowered:
        return f"Insufficient disk space for snapshot. Delete old snapshots to free space.{ctx_str}"
    # daemon flattens anyhow chains via `format!("{:#}", e)`, so inner io errors leak generic substrings.
    if "cwd scan failed" in lowered:
        return (
            "ws-ckpt could not scan /proc to verify workspace occupants "
            "(typically a transient /proc or canonicalize race). "
            "This is retryable — wait a moment and try again."
            f"{ctx_str}"
        )
    if "have cwd inside workspace" in lowered:
        return (
            "Other processes have their working directory inside the workspace. "
            "ws-ckpt cannot proceed because the symlink swap would break those processes. "
            "This is NOT retryable. The user must move affected processes out of the workspace."
            f"{ctx_str}"
        )
    if "daemon is not running" in lowered or "daemon is starting up" in lowered:
        return f"ws-ckpt daemon is not responding. Is it running?{ctx_str}"
    if "not found" in lowered and "snapshot" in lowered:
        return f"Snapshot not found.{ctx_str}"
    if "not found" in lowered and "workspace" in lowered:
        return f"Workspace not found.{ctx_str}"
    if _TIMEOUT_ERROR_RE.search(lowered):
        return f"Command timed out.{ctx_str}"

    return f"{diagnostic.strip()}{ctx_str}"


class CheckpointManager:
    """Manages ws-ckpt CLI operations.

    Provides synchronous methods for initializing the workspace and creating
    checkpoints. The plugin does not maintain an in-memory snapshot cache —
    `ws-ckpt list` is the single source of truth, queried on demand by tools.
    """

    def __init__(self, config: HermesPluginConfig) -> None:
        self._config = config
        self._turn_count: int = 0
        self._checkpoint_cli_supported: Optional[bool] = None
        self._version_lock = threading.Lock()
        # Registrations restored by each session; only that session consumes them.
        self.rollback_workspaces_by_session: Dict[str, Set[str]] = {}

    @property
    def config(self) -> HermesPluginConfig:
        """Expose the plugin config for hooks and tool handlers."""
        return self._config

    def set_workspace(self, workspace: str) -> None:
        """Update the in-process workspace path."""
        self._config.workspace = workspace

    def set_auto_checkpoint(self, enabled: bool) -> None:
        """Update the in-process auto-checkpoint flag."""
        self._config.auto_checkpoint = enabled

    def advance_turn(self) -> int:
        """Increment and return the turn counter."""
        self._turn_count += 1
        return self._turn_count

    def remember_rollback(self, workspace: str, session_id: str) -> None:
        """Record a restored registration only when the host identifies the session."""
        if not session_id:
            return
        self.rollback_workspaces_by_session.setdefault(session_id, set()).add(workspace)

    def take_rollback_workspaces(self, session_id: str) -> Set[str]:
        """Consume this session's state even when its turn cannot create a checkpoint."""
        if not session_id:
            return set()
        return self.rollback_workspaces_by_session.pop(session_id, set())

    # ------------------------------------------------------------------
    # CLI execution
    # ------------------------------------------------------------------

    def _run(self, args: List[str]) -> CommandOutput:
        """Execute a ws-ckpt CLI command and return structured output."""
        try:
            result = subprocess.run(
                [WS_CKPT_BIN, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DEFAULT_TIMEOUT_S,
                env={**os.environ, "WS_CKPT_AGENT_NAME": "hermes"},
            )
            return CommandOutput(
                exit_code=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            )
        except subprocess.TimeoutExpired:
            return CommandOutput(
                exit_code=1,
                stdout="",
                stderr=f"Command timed out after {DEFAULT_TIMEOUT_S} seconds",
            )
        except FileNotFoundError:
            return CommandOutput(
                exit_code=127,
                stdout="",
                stderr=f"{WS_CKPT_BIN} binary not found on PATH",
            )
        except Exception as e:
            return CommandOutput(
                exit_code=1,
                stdout="",
                stderr=str(e),
            )

    # ------------------------------------------------------------------
    # High-level operations
    # ------------------------------------------------------------------

    def status_workspace(self, workspace: Optional[str] = None) -> CommandOutput:
        """Query daemon status for a workspace.

        Equivalent to: ws-ckpt status --workspace <ws>
        """
        target = workspace if workspace is not None else self._config.workspace
        return self._run(["status", *cli_option_args("--workspace", target)])

    def init_workspace(self, workspace: Optional[str] = None) -> CommandOutput:
        """Initialize a workspace for ws-ckpt management.

        Equivalent to: ws-ckpt init --workspace <ws>
        """
        target = workspace if workspace is not None else self._config.workspace
        return self._run(["init", *cli_option_args("--workspace", target)])

    def _checkpoint_version_error(self) -> Optional[str]:
        """Probe once per manager, including concurrent turn-end hooks."""
        with self._version_lock:
            if self._checkpoint_cli_supported is None:
                version = self._run(["--version"])
                if version.exit_code != 0:
                    return map_error_to_message(version.stderr)
                match = re.fullmatch(
                    r"ws-ckpt ([0-9]+)\.([0-9]+)\.[0-9]+", version.stdout.strip()
                )
                self._checkpoint_cli_supported = bool(
                    match and (int(match[1]), int(match[2])) >= (0, 8)
                )
            if not self._checkpoint_cli_supported:
                return "Upgrade ws-ckpt to 0.8.0 or later to create checkpoints."
        return None

    def create_checkpoint(
        self,
        snapshot_id: str,
        message: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        *,
        workspace: Optional[str] = None,
    ) -> CheckpointResult:
        """Create a checkpoint (snapshot) of the workspace.

        Hooks pass the selector they checked because another session can
        change the configured default while a daemon call is in progress.

        Equivalent to:
            ws-ckpt checkpoint --json --workspace <ws> --snapshot <id> [--message <msg>] [--metadata <json>]
        """
        target = workspace if workspace is not None else self._config.workspace
        version_error = self._checkpoint_version_error()
        if version_error is not None:
            return CheckpointResult(success=False, message=version_error)
        args = [
            "checkpoint",
            "--json",
            *cli_option_args("--workspace", target),
            *cli_option_args("--snapshot", snapshot_id),
        ]

        if message:
            # Callers already shorten long text and append an ellipsis; slicing
            # that result again drops the marker, so only shorten what still
            # exceeds the limit and leave room for the marker.
            if len(message) > MSG_TRUNCATE_LEN:
                message = message[:MSG_TRUNCATE_LEN - 3] + "..."
            args.extend(checkpoint_message_args(message))

        if metadata:
            args.extend(cli_option_args("--metadata", json.dumps(metadata)))

        return _checkpoint_result(self._run(args), snapshot_id)


def _checkpoint_result(output: CommandOutput, snapshot_id: str) -> CheckpointResult:
    # Exit 1 or 2 can carry a complete verdict on stdout with no stderr.
    try:
        reply = json.loads(output.stdout)
    except json.JSONDecodeError:
        reply = None
    unknown = (
        "Checkpoint outcome unknown. The snapshot may exist. "
        f"Look for {snapshot_id!r} in ws-ckpt list -w <workspace> before retrying."
    )
    if isinstance(reply, dict) and reply.get("schema") == "ws-ckpt.checkpoint.v1":
        status = reply.get("status")
        created = reply.get("created")
        if status == "unknown" and "created" in reply and created is None:
            return CheckpointResult(success=False, message=unknown)
        if status == "known_no_effect" and created is False:
            code, detail = reply.get("code"), reply.get("message")
            if isinstance(code, str) and isinstance(detail, str):
                return CheckpointResult(
                    success=False,
                    message=map_error_to_message(
                        f"Error [{code}]: {detail}", {"id": snapshot_id}
                    ),
                )
        if output.exit_code == 0:
            if (
                status == "succeeded"
                and created is True
                and reply.get("snapshot_id") == snapshot_id
            ):
                return CheckpointResult(
                    success=True, snapshot=snapshot_id,
                    message=f"Checkpoint created: {snapshot_id}",
                )
            reason = reply.get("reason")
            if status == "skipped" and created is False and isinstance(reason, str):
                return CheckpointResult(
                    success=True, skipped=True, reason=reason, message=reason
                )
    return CheckpointResult(
        success=False,
        message=map_error_to_message(output.stderr, {"id": snapshot_id})
        if output.stderr else unknown,
    )


# ---------------------------------------------------------------------------
# Singleton & workspace helpers (shared by __init__ and tools)
# ---------------------------------------------------------------------------

# Serialize config read/modify/save and cron sync within this process.
# Take this before the per-user crontab lock. Config updates may themselves
# call get_manager() before the singleton has been initialized.
plugin_config_lock = threading.RLock()
_manager: Optional[CheckpointManager] = None


def get_manager() -> CheckpointManager:
    """Return (or create) the singleton CheckpointManager."""
    global _manager
    if _manager is None:
        with plugin_config_lock:
            if _manager is None:
                config = load_config()
                _manager = CheckpointManager(config)
                emit_diagnostic("[ws-ckpt] Plugin initialized")
    return _manager


def resolve_workspace_path(
    workspace: str, *, require_absolute_path_or_id: bool = False
) -> str:
    """Resolve bare selectors through the daemon, preserving its registered path."""
    config_hint = "Use an absolute path or a registered workspace ID."
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError(
            f"Cannot resolve workspace {workspace!r}: workspace path is empty."
        )
    if "\x00" in workspace or any(ord(ch) < 32 or ord(ch) == 127 for ch in workspace):
        raise ValueError(
            f"Cannot resolve workspace {workspace!r}: workspace path contains NUL or control characters."
        )
    if is_workspace_path_selector(workspace):
        if require_absolute_path_or_id and not Path(workspace).is_absolute():
            raise ValueError(config_hint)
        return workspace
    try:
        output = get_manager()._run(
            ["status", *cli_option_args("--workspace", workspace), "--format", "json"]
        )
        if output.exit_code:
            raise ValueError(output.stderr or output.stdout)
        report = json.loads(output.stdout)
        entries = report.get("workspaces") if isinstance(report, dict) else None
        entry = (
            entries[0]
            if isinstance(entries, list)
            and len(entries) == 1
            and isinstance(entries[0], dict)
            else {}
        )
        resolved_path = entry.get("path")
        if (
            not isinstance(resolved_path, str)
            or not resolved_path.strip()
            or "\x00" in resolved_path
            or "\n" in resolved_path
            or "\r" in resolved_path
            or not Path(resolved_path).is_absolute()
        ):
            raise ValueError("expected one registered workspace with an absolute path")
        # Status can resolve a bare relative directory as well as an ID.
        if require_absolute_path_or_id and entry.get("ws_id") != workspace:
            raise ValueError("selector does not match the registered workspace ID")
        return resolved_path
    except (OSError, ValueError, TypeError) as error:
        hint = (
            config_hint
            if require_absolute_path_or_id
            else "Check daemon status or use the registered absolute path."
        )
        raise ValueError(f"Cannot resolve workspace {workspace!r}: {error}. {hint}") from error


def workspace_registration_path(workspace: str) -> str:
    """Resolve parent aliases while preserving the final workspace symlink."""
    path = Path(workspace)
    try:
        # The daemon replaces the final symlink during rollback. Only its
        # parent belongs in canonical identity; resolving the whole path
        # would make that identity depend on the currently live snapshot.
        if path.name == "..":
            return str(path.resolve(strict=True))
        return str(path.parent.resolve(strict=True) / path.name)
    except (OSError, RuntimeError):
        # Keep an unavailable registration addressable by its exact spelling;
        # do not invent an alias by cancelling unresolved '..' components.
        return str(path.absolute())


def cwd_inside_workspace(workspace: str) -> tuple[bool, str]:
    """Return (inside, cwd) — whether the current cwd is the workspace or a descendant."""
    try:
        cwd = Path(os.getcwd()).resolve()
    except (FileNotFoundError, OSError):
        return False, ""
    if not isinstance(workspace, str) or not workspace.strip():
        return False, str(cwd)
    if "\x00" in workspace:
        raise ValueError(
            f"Cannot check workspace {workspace!r}: path contains NUL character."
        )
    ws_path = Path(workspace).resolve()
    return cwd == ws_path or ws_path in cwd.parents, str(cwd)


def cwd_inside_workspace_reason(cwd: str, workspace: str) -> str:
    return (
        f"Refused: cwd={cwd} is inside workspace={workspace}. "
        "ws-ckpt replaces the workspace inode during init/checkpoint/rollback, "
        "which would invalidate the process cwd. "
        "The user must launch the session from outside the workspace directory."
    )
