"""Crontab management for scheduled ws-ckpt snapshots."""

from __future__ import annotations

import fcntl
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import List, Optional

_LOCK_PATH = os.path.join(tempfile.gettempdir(), "ws-ckpt-cron.lock")

_CRON_RE = re.compile(r"^\S+(?:[ \t]+\S+){4}$")
_CRON_UNSAFE_SCHEDULE_CHARS = ("\n", "\r", "%")
# Cron pairs backslashes before %, so a literal backslash before % cannot be
# escaped reliably; such workspaces are rejected instead.
_CRON_UNSAFE_WORKSPACE_SEQ = "\\%"
# A generated launcher is a single word, quoted with shlex.quote or OpenClaw's shellQuote.
_CRON_JOB = re.compile(
    r"[ \t]*(?:[^\s#=]+[ \t]+){5}('(?:[^']|'\\''|'\"'\"')*'|[\w@%+=:,./-]+) "
)


def _snapshot_args(workspace: str, id_flag: str) -> str:
    # Vixie cron turns unescaped % into newlines (stdin) even inside single quotes.
    quoted_ws = ("'" + workspace.replace("'", "'\\''") + "'").replace("%", "\\%")
    return (
        f"checkpoint -w {quoted_ws} {id_flag} "
        '"cron-$(date +\\%s)" -m "scheduled snapshot"'
        " --metadata '{\"auto\":true,\"type\":\"cron\"}'"
        " >/dev/null 2>&1"
    )


def _build_cron_line(workspace: str, schedule: str, binary: str) -> str:
    return f"{schedule} {shlex.quote(binary)} {_snapshot_args(workspace, '-s')}"


def _read_crontab() -> Optional[List[str]]:
    """Return current crontab lines, or None on failure."""
    try:
        result = subprocess.run(
            ["crontab", "-l"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            # "no crontab for <user>" is normal (exit 1 on first use)
            if result.returncode == 1 and "no crontab for" in (result.stderr or ""):
                return []
            return None
        return [l for l in result.stdout.splitlines() if l]
    except Exception:
        return None


def _write_crontab(lines: List[str]) -> bool:
    content = "\n".join(lines)
    if content and not content.endswith("\n"):
        content += "\n"
    try:
        result = subprocess.run(
            ["crontab", "-"],
            input=content, capture_output=True, text=True, timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def _match_workspace(line: str, workspace: str) -> bool:
    job = _CRON_JOB.match(line)
    if job is None:
        return False
    launcher = job[1].strip("'")
    if launcher != "ws-ckpt" and not (
        launcher.startswith("/") and launcher.endswith("/ws-ckpt")
    ):
        return False
    # The original plugin used -i for the generated snapshot ID.
    args = line[job.end():]
    return args == _snapshot_args(workspace, "-s") or args == _snapshot_args(workspace, "-i")


def _trim_cron_padding(expr: str) -> str:
    return expr.strip(" \t")


def _schedule_index(schedules: List[str], expr: str) -> Optional[int]:
    # Prefer the exact saved entry; older configs may retain different padding.
    normalized = _trim_cron_padding(expr)
    fallback = None
    for index, entry in enumerate(schedules):
        if entry == expr:
            return index
        if fallback is None and isinstance(entry, str) and _trim_cron_padding(entry) == normalized:
            fallback = index
    return fallback


def validate_cron_expr(expr: str) -> bool:
    """Return True if expr looks like a valid single-line 5-field cron expression."""
    if any(ch in expr for ch in _CRON_UNSAFE_SCHEDULE_CHARS):
        return False
    return bool(_CRON_RE.match(_trim_cron_padding(expr)))


def parse_schedules_update(value: str, current: List[str]) -> tuple[Optional[List[str]], Optional[str]]:
    """Parse a cronSchedules sub-command and apply it to current list.

    Returns (new_list, None) on success or (None, error_message) on failure.
    """
    import json as _json

    sub_action, _, sub_val = value.strip().partition(" ")
    sub_action = sub_action.lower()
    sub_val = sub_val.strip()
    if len(sub_val) >= 2 and sub_val[0] == sub_val[-1] and sub_val[0] in ('"', "'"):
        sub_val = sub_val[1:-1]

    result = list(current)
    if sub_action == "add":
        normalized = _trim_cron_padding(sub_val)
        if not normalized:
            return None, "add requires a cron expression"
        if not validate_cron_expr(sub_val):
            return None, f'Invalid cron expression: "{sub_val}". Expected 5 fields, e.g. "0 * * * *"'
        if _schedule_index(result, sub_val) is None:
            result.append(normalized)
    elif sub_action == "remove":
        normalized = _trim_cron_padding(sub_val)
        if not normalized:
            return None, "remove requires a cron expression"
        idx = _schedule_index(result, sub_val)
        if idx is not None:
            result.pop(idx)
        else:
            return None, f'"{normalized}" not found in current schedules'
    elif sub_action == "set":
        try:
            parsed = _json.loads(sub_val)
            if not isinstance(parsed, list):
                raise ValueError
            normalized_list: List[str] = []
            for idx, e in enumerate(parsed):
                if not isinstance(e, str):
                    kind = "null" if e is None else type(e).__name__
                    return None, f"cronSchedules[{idx}] must be a string; got {kind}"
                if not validate_cron_expr(e):
                    return None, f'Invalid cron expression in array: "{e}"'
                normalized_list.append(_trim_cron_padding(e))
            result = normalized_list
        except (ValueError, _json.JSONDecodeError):
            return None, "set requires a JSON array, e.g. '[\"0 * * * *\"]'"
    else:
        return None, (
            f'Unknown cronSchedules sub-action: {sub_action}. '
            'Use: add "EXPR", remove "EXPR", or set \'["EXPR"]\''
        )
    return result, None


class CrontabManager:
    """Manage crontab entries for ws-ckpt scheduled snapshots."""

    @staticmethod
    def _with_lock(fn):
        """Execute fn while holding an exclusive flock to prevent TOCTOU races."""
        fd = os.open(_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fn()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def sync(workspace: str, schedules: List[str]) -> bool:
        def _do():
            # Fail closed: never touch the crontab when an interpolated
            # value could split a line or inject stdin via % (see _build_cron_line).
            if (
                "\n" in workspace
                or "\r" in workspace
                or any(
                    any(ch in s for ch in _CRON_UNSAFE_SCHEDULE_CHARS)
                    for s in schedules
                )
            ):
                return False
            # A backslash before % cannot reach the job intact, so refuse to
            # install new lines for it; removal (empty schedules) still drops
            # entries the exact ownership match recognizes.
            if schedules and _CRON_UNSAFE_WORKSPACE_SEQ in workspace:
                return False
            binary = ""
            if schedules:
                executable = shutil.which("ws-ckpt")
                if executable is None:
                    return False
                # Save the discovered absolute command: cron has a restricted
                # PATH, and resolving a launcher symlink would pin an old release.
                binary = os.path.abspath(executable)
                if any(character in binary for character in ("\n", "\r", "%")):
                    return False
            lines = _read_crontab()
            if lines is None:
                return False
            kept = [l for l in lines if not _match_workspace(l, workspace)]
            for s in schedules:
                kept.append(_build_cron_line(workspace, s, binary))
            return _write_crontab(kept)
        return CrontabManager._with_lock(_do)

    @staticmethod
    def remove(workspace: str) -> bool:
        return CrontabManager.sync(workspace, [])

    @staticmethod
    def sync_with_retry(workspace: str, schedules: List[str], retries: int = 3) -> bool:
        for _ in range(retries):
            if CrontabManager.sync(workspace, schedules):
                return True
        return False

    @staticmethod
    def remove_with_retry(workspace: str, retries: int = 3) -> bool:
        return CrontabManager.sync_with_retry(workspace, [], retries)

    @staticmethod
    def migrate(old_workspace: str, new_workspace: str, schedules: List[str]) -> List[str]:
        """Remove old crontab entries and install under new workspace. Returns warnings."""
        warnings: List[str] = []
        if old_workspace and old_workspace != new_workspace:
            if not CrontabManager.remove_with_retry(old_workspace):
                warnings.append(
                    f"WARNING: Failed to remove cron entries for old workspace {old_workspace}. "
                    f"Run `crontab -e` to manually remove lines containing -w '{old_workspace}'."
                )
        if schedules:
            if not CrontabManager.sync_with_retry(new_workspace, schedules):
                warnings.append(
                    f"WARNING: Failed to install cron entries for {new_workspace}. "
                    f"Cron snapshots will not run until next session start or manual retry."
                )
        return warnings

    @staticmethod
    def list_installed(workspace: str) -> List[str]:
        lines = _read_crontab()
        if lines is None:
            return []
        result: List[str] = []
        for line in lines:
            if not _match_workspace(line, workspace):
                continue
            parts = line.split()
            if len(parts) >= 5:
                result.append(" ".join(parts[:5]))
        return result
