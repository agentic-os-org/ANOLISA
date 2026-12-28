"""ws-ckpt Hermes plugin — workspace checkpoint on each conversation turn.

Implements the Hermes Plugin interface: ``register(ctx)`` is called once at
plugin load time and registers three hooks:

- ``on_session_start`` — create an initial baseline checkpoint.
- ``pre_llm_call``     — capture the latest user message for later use.
- ``on_session_end``   — create a turn-end checkpoint with the captured message.

Note: Hermes fires ``on_session_end`` at the end of every ``run_conversation()``
call, which is per-turn (one user message), not per-session.
"""

from __future__ import annotations

import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Any

from .checkpoint_manager import (
    CommandOutput,
    cwd_inside_workspace,
    cwd_inside_workspace_reason,
    get_manager,
    plugin_config_lock,
    resolve_workspace_path,
    workspace_registration_path,
)
from .config import MSG_TRUNCATE_LEN, emit_diagnostic
from .cron import STALE_CRON_WARNING, CrontabManager
from .tools import TOOLS, check_ws_ckpt_available

# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

_last_user_message: dict[str, str] = {}
_msg_lock = threading.Lock()
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


# ---------------------------------------------------------------------------
# Hook callbacks
# ---------------------------------------------------------------------------


def _has_configured_workspace(workspace: Any) -> bool:
    """Return True when workspace is a non-empty, non-whitespace string."""
    return isinstance(workspace, str) and bool(workspace.strip())


def _warn_checkpoint_skipped(reason: str) -> None:
    """Record a skipped checkpoint in the host's diagnostic output."""
    emit_diagnostic(
        f"[ws-ckpt] Automatic checkpoint skipped: {reason.rstrip('.')}. "
        "Run ws-ckpt-config view to check the configuration."
    )


def _init_already_registered(output: CommandOutput) -> bool:
    """Return True only when the CLI's first diagnostic confirms registration."""
    if output.exit_code == 0:
        return False
    stderr = _ANSI_ESCAPE_RE.sub("", output.stderr)
    return stderr.startswith("Error [AlreadyInitialized]:")


def _resolve_workspace_or_skip(
    workspace: str, warning_prefix: str
) -> str | None:
    """Resolve a workspace or skip this operation if lookup fails."""
    try:
        return resolve_workspace_path(workspace)
    except ValueError as error:
        _warn_checkpoint_skipped(f"{warning_prefix}: {error}")
        return None


def _refuse_if_cwd_inside_workspace(workspace: str) -> bool:
    """Refuse this checkpoint when cwd is inside or unresolvable."""
    try:
        inside, cwd = cwd_inside_workspace(workspace)
    except (OSError, RuntimeError, ValueError) as error:
        _warn_checkpoint_skipped(
            f"cannot resolve workspace path {workspace!r}: {error}"
        )
        return True
    if not inside:
        return False
    _warn_checkpoint_skipped(cwd_inside_workspace_reason(cwd, workspace))
    return True


def _on_session_start(session_id: str = "", model: str = "", **_: Any) -> None:
    """Handle on_session_start — init the workspace then create a baseline checkpoint."""
    manager = get_manager()

    # Read and sync together so a session cannot reinstall a removed job.
    with plugin_config_lock:
        ws = manager.config.workspace
        has_workspace = _has_configured_workspace(ws)
        schedules = manager.config.cron_schedules
        if has_workspace and "\x00" not in ws and schedules:
            try:
                CrontabManager.clear_last_lock_error()
                if CrontabManager.sync_with_retry(ws, schedules):
                    emit_diagnostic(
                        f"[ws-ckpt] Cron synced: {len(schedules)} schedule(s)"
                    )
                else:
                    lock_err = CrontabManager.last_lock_error()
                    if lock_err is not None:
                        emit_diagnostic(
                            f"[ws-ckpt] Cron sync failed due to cron lock failure: "
                            f"{lock_err.message} {STALE_CRON_WARNING}"
                        )
                    else:
                        emit_diagnostic(
                            f"[ws-ckpt] Cron sync failed after 3 attempts. {STALE_CRON_WARNING}"
                        )
            except Exception as e:
                emit_diagnostic(f"[ws-ckpt] Cron sync error: {e}. {STALE_CRON_WARNING}")
        auto_checkpoint = manager.config.auto_checkpoint

    if not auto_checkpoint:
        return

    if not has_workspace:
        _warn_checkpoint_skipped("no workspace configured")
        return

    resolved_workspace = _resolve_workspace_or_skip(
        ws, "initial workspace lookup failed"
    )
    if resolved_workspace is None:
        return

    if _refuse_if_cwd_inside_workspace(resolved_workspace):
        return

    # Eager-init avoids the implicit init-on-first-checkpoint cost. A confirmed
    # live registration is already sufficient for this and later sessions; other
    # failures still stop the hook before a baseline can be created.
    init_output = manager.init_workspace(workspace=resolved_workspace)
    if init_output.exit_code != 0 and not _init_already_registered(init_output):
        reason = init_output.stderr.strip() or init_output.stdout.strip()
        if not reason:
            if init_output.exit_code < 0:
                reason = f"terminated by signal {-init_output.exit_code}"
            else:
                reason = f"exit code {init_output.exit_code}"
        emit_diagnostic(f"[ws-ckpt] init failed ✗ {reason}")
        return

    snapshot_id = secrets.token_hex(4)
    timestamp = datetime.now(timezone.utc).isoformat()

    metadata = {
        "event": "session_start",
        "turn": 0,
        "timestamp": timestamp,
    }

    result = manager.create_checkpoint(
        snapshot_id=snapshot_id,
        message="session-start",
        metadata=metadata,
        workspace=ws,
    )

    if result.skipped:
        reason = result.reason or result.message
        emit_diagnostic(f"[ws-ckpt] Initial snapshot skipped: {reason}")
    elif result.success:
        emit_diagnostic(f"[ws-ckpt] Initial snapshot saved ✓ {result.snapshot}")
    else:
        emit_diagnostic(f"[ws-ckpt] Initial snapshot failed ✗ {result.message}")


def _on_pre_llm_call(
    user_message: str = "",
    session_id: str = "",
    is_first_turn: bool = False,
    **_: Any,
) -> None:
    """Capture the latest user message for use in on_session_end."""
    if not session_id:
        return
    with _msg_lock:
        _last_user_message[session_id] = user_message


def _on_session_end(
    session_id: str = "",
    completed: bool = True,
    interrupted: bool = False,
    **_: Any,
) -> None:
    """Handle on_session_end — create a checkpoint after the turn."""
    # Consume this turn's message even when its checkpoint will be skipped.
    with _msg_lock:
        raw_message = _last_user_message.pop(session_id, "") if session_id else ""

    manager = get_manager()

    restored = manager.take_rollback_workspaces(session_id)
    if not manager.config.auto_checkpoint:
        return

    ws = manager.config.workspace
    if not _has_configured_workspace(ws):
        _warn_checkpoint_skipped("no workspace configured")
        return

    warning_prefix = (
        "rollback suppression lookup failed"
        if restored
        else "workspace lookup failed"
    )
    resolved_workspace = _resolve_workspace_or_skip(ws, warning_prefix)
    if resolved_workspace is None:
        return

    if restored:
        workspace = workspace_registration_path(resolved_workspace)
        if workspace in restored:
            return

    if _refuse_if_cwd_inside_workspace(resolved_workspace):
        return

    if isinstance(raw_message, str) and raw_message:
        truncated_message = raw_message[:MSG_TRUNCATE_LEN]
        if len(raw_message) > MSG_TRUNCATE_LEN:
            truncated_message += "..."
    else:
        truncated_message = "agent turn"

    turn = manager.advance_turn()
    snapshot_id = secrets.token_hex(4)
    timestamp = datetime.now(timezone.utc).isoformat()

    metadata = {
        "event": "turn_end",
        "turn": turn,
        "timestamp": timestamp,
        "success": completed,
    }

    result = manager.create_checkpoint(
        snapshot_id=snapshot_id,
        message=truncated_message,
        metadata=metadata,
        workspace=ws,
    )

    if result.skipped:
        reason = result.reason or result.message
        emit_diagnostic(f"[ws-ckpt] Turn {turn} snapshot skipped: {reason}")
    elif result.success:
        emit_diagnostic(f"[ws-ckpt] Turn {turn} snapshot saved ✓ {result.snapshot}")
    else:
        emit_diagnostic(f"[ws-ckpt] Turn {turn} snapshot failed ✗ {result.message}")


# ---------------------------------------------------------------------------
# Plugin registration entry point
# ---------------------------------------------------------------------------


def register(ctx) -> None:  # noqa: ANN001
    """Register ws-ckpt hooks and tools with the Hermes plugin system."""
    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("on_session_end", _on_session_end)

    # Register tools
    for name, schema, handler, emoji in TOOLS:
        ctx.register_tool(
            name=name,
            toolset="ws-ckpt",
            schema=schema,
            handler=handler,
            check_fn=check_ws_ckpt_available,
            emoji=emoji,
        )
