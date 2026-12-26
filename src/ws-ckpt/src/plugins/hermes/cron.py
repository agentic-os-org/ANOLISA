"""Crontab management for scheduled ws-ckpt snapshots."""

from __future__ import annotations

from dataclasses import dataclass
import errno
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from typing import Callable, List, Literal, Optional


logger = logging.getLogger(__name__)

STALE_CRON_WARNING = (
    "Previously installed cron jobs may still be active. "
    "Check `crontab -l` before removing any jobs."
)


@dataclass(frozen=True)
class CronLockError:
    """Structured diagnostic produced when cron lock acquisition fails."""

    kind: Literal["timeout", "os_error"]
    lock_path: str
    message: str
    os_error: Optional[str] = None


_thread_state = threading.local()


def _format_os_error(exc: OSError) -> str:
    code = errno.errorcode.get(exc.errno) if exc.errno is not None else None
    text = str(exc)
    if code and code not in text:
        return f"{code}: {text}" if text else code
    return text or exc.__class__.__name__


def _format_lock_timeout_error(lock_path: str) -> str:
    quoted_path = shlex.quote(lock_path)
    return (
        f"Timed out acquiring cron lock directory {lock_path}: another sync may "
        "be running or a previous holder exited without releasing it. Confirm "
        f"no live holder process is running, then run `rmdir {quoted_path}`."
    )


def _format_lock_obstruction_error(lock_path: str, kind: str) -> str:
    quoted_path = shlex.quote(lock_path)
    return (
        f"Timed out acquiring cron lock directory {lock_path}: the path is "
        f"occupied by a {kind}, not a directory. Confirm no live holder "
        f"process is running, then remove it with `rm {quoted_path}`."
    )


def _lock_path_obstruction_kind(lock_path: str) -> Optional[str]:
    try:
        mode = os.lstat(lock_path).st_mode
    except OSError:
        return None
    if stat.S_ISDIR(mode):
        return None
    if stat.S_ISLNK(mode):
        return "symbolic link"
    if stat.S_ISREG(mode):
        return "regular file"
    return "non-directory entry"


def _format_lock_os_error(lock_path: str, os_error: str) -> str:
    quoted_path = shlex.quote(lock_path)
    return (
        f"Failed to create cron lock directory {lock_path} ({os_error}). "
        "Check parent directory permissions and filesystem state; if a stale "
        "lock directory exists after confirming no live holder process is "
        f"running, run `rmdir {quoted_path}`."
    )


def _default_lock_path() -> str:
    """Return the per-user lock directory shared by Hermes and OpenClaw.

    Uses a dedicated `.lockdir` name scoped by UID so existing hosts with a
    legacy Hermes `ws-ckpt-cron.lock` regular file are not blocked on upgrade
    and distinct users editing their own crontabs do not contend in /tmp.
    """
    return os.path.join(tempfile.gettempdir(), f"ws-ckpt-cron-{os.getuid()}.lockdir")


_LOCK_PATH = _default_lock_path()
_LOCK_MAX_WAIT_S = 5.0
_LOCK_POLL_INTERVAL_S = 0.05

# Fields exclude # and = so a validated schedule is always recognizable
# as a plugin-owned crontab line by _CRON_JOB below.
_CRON_RE = re.compile(r"^[^\s#=]+(?:[ \t]+[^\s#=]+){4}$")
_CRON_UNSAFE_SCHEDULE_CHARS = ("\n", "\r", "%")
# Cron pairs backslashes before %, so a literal backslash before % cannot be
# escaped reliably; such workspaces are rejected instead.
_CRON_UNSAFE_WORKSPACE_SEQ = "\\%"
# A generated launcher is a single word, quoted with shlex.quote or OpenClaw's shellQuote.
_CRON_JOB = re.compile(
    r"[ \t]*(?:[^\s#=]+[ \t]+){5}('(?:[^']|'\\''|'\"'\"')*'|[\w@%+=:,./-]+) "
)


def _valid_cron_path(path: str) -> bool:
    # Python can preserve undecodable filesystem bytes as surrogate escapes.
    try:
        if os.fsencode(path) == path.encode("utf-8"):
            return True
    except UnicodeEncodeError:
        pass
    logger.warning("[ws-ckpt] Cannot schedule snapshots here. Use a valid UTF-8 path.")
    return False


# Mirrors the CLI's generated-ID grammar: ws- plus six lowercase hex digits,
# optionally a u32 collision suffix without leading zeros (ws-abc123-2).
_WS_ID_RE = re.compile(r"ws-[0-9a-f]{6}(?:-(0|[1-9][0-9]*))?")


def _is_generated_ws_id(workspace: str) -> bool:
    """Whether a selector matches the daemon's generated workspace ID format."""
    match = _WS_ID_RE.fullmatch(workspace)
    if match is None:
        return False
    suffix = match.group(1)
    return suffix is None or int(suffix) <= 0xFFFFFFFF


def _cron_workspace(workspace: str) -> Optional[str]:
    """Match the CLI's selector in the plugin's cwd, before cron changes it."""
    if not workspace.strip():
        return None
    if os.path.isabs(workspace) or _is_generated_ws_id(workspace):
        return workspace
    try:
        cwd = os.getcwd()
    except OSError:
        return None
    if not _valid_cron_path(cwd):
        return None
    if workspace == ".":
        return cwd
    if workspace == "..":
        return os.path.dirname(cwd)
    # Preserve the registered symlink and any symlink/.. traversal.
    return os.path.join(cwd, workspace)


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


def _decode_crontab_bytes(data: bytes) -> str:
    return data.decode("utf-8", errors="surrogateescape")


def _encode_crontab_bytes(text: str) -> bytes:
    return text.encode("utf-8", errors="surrogateescape")


def _read_crontab() -> Optional[List[str]]:
    """Return current crontab lines, or None on failure."""
    try:
        result = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            timeout=10,
        )
        if result.returncode != 0:
            stderr = _decode_crontab_bytes(result.stderr or b"")
            # "no crontab for <user>" is normal (exit 1 on first use)
            if result.returncode == 1 and "no crontab for" in stderr:
                return []
            return None
        # Split strictly on LF bytes so embedded CR bytes inside unrelated
        # commands or comments are preserved verbatim across rewrites.
        return [
            _decode_crontab_bytes(line)
            for line in (result.stdout or b"").split(b"\n")
            if line
        ]
    except Exception:
        return None


def _write_crontab(lines: List[str]) -> bool:
    content = "\n".join(lines)
    if content and not content.endswith("\n"):
        content += "\n"
    try:
        result = subprocess.run(
            ["crontab", "-"],
            input=_encode_crontab_bytes(content),
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def _match_workspace(line: str, workspace: str, target: Optional[str] = None) -> bool:
    job = _CRON_JOB.match(line)
    if job is None:
        return False
    launcher = job[1].strip("'")
    if launcher != "ws-ckpt" and not (
        launcher.startswith("/") and launcher.endswith("/ws-ckpt")
    ):
        return False
    # Older jobs used the literal relative selector or the original -i flag.
    # Compare lossless wire bytes so surrogate-escaped C-locale env/path
    # strings match the UTF-8 crontab entry written on disk. Ignore only a
    # single trailing CR (e.g., an external CRLF edit) without stripping
    # embedded CR bytes.
    args_bytes = _encode_crontab_bytes(line[job.end():])
    if args_bytes.endswith(b"\r"):
        args_bytes = args_bytes[:-1]
    return any(
        args_bytes == _encode_crontab_bytes(_snapshot_args(selector, flag))
        for selector in {workspace, target} if selector is not None
        for flag in ("-s", "-i")
    )


def _trim_cron_padding(expr: str) -> str:
    return expr.strip(" \t")


def dedupe_cron_schedules(schedules: List[str]) -> List[str]:
    """Return schedules deduplicated by space/tab-trimmed expression while preserving order."""
    seen: set[str] = set()
    unique: List[str] = []
    for entry in schedules:
        normalized = _trim_cron_padding(entry)
        if normalized not in seen:
            seen.add(normalized)
            unique.append(normalized)
    return unique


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
    # Validator policy, separate from ownership matching: reject ASCII
    # controls other than the tab field separator. The ownership matcher
    # would still match some of these fields (e.g. DEL), so this explicit
    # check is what keeps such schedules out.
    if any((ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F for ch in expr):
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

    result = list(dict.fromkeys(current))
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
            result = list(dict.fromkeys(normalized_list))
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
    def last_lock_error() -> Optional[CronLockError]:
        """Return the last lock-acquisition error recorded on the current thread."""
        return getattr(_thread_state, "last_lock_error", None)

    @staticmethod
    def clear_last_lock_error() -> None:
        """Clear any lock-acquisition error recorded on the current thread."""
        _thread_state.last_lock_error = None

    @staticmethod
    def _with_lock(fn: Callable[[], bool]) -> bool:
        """Execute fn while holding an exclusive lock directory to prevent TOCTOU races.

        Uses atomic mkdir so Hermes and OpenClaw share one cross-plugin lock
        protocol. Fails closed on acquisition timeout or any non-contention OS
        error, records a structured diagnostic + warning log, and only removes
        the lock directory when this caller created it.
        """
        _thread_state.last_lock_error = None
        deadline = time.monotonic() + _LOCK_MAX_WAIT_S
        acquired = False
        while not acquired:
            try:
                os.mkdir(_LOCK_PATH, 0o700)
                acquired = True
            except FileExistsError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    obstruction_kind = _lock_path_obstruction_kind(_LOCK_PATH)
                    message = (
                        _format_lock_obstruction_error(_LOCK_PATH, obstruction_kind)
                        if obstruction_kind is not None
                        else _format_lock_timeout_error(_LOCK_PATH)
                    )
                    err = CronLockError(
                        kind="timeout",
                        lock_path=_LOCK_PATH,
                        message=message,
                    )
                    _thread_state.last_lock_error = err
                    logger.warning("[ws-ckpt] %s", err.message)
                    return False
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
            except OSError as exc:
                # Non-contention failures (e.g. EACCES, ENOENT, EROFS) cannot
                # clear by waiting; fail closed immediately like OpenClaw.
                detail = _format_os_error(exc)
                err = CronLockError(
                    kind="os_error",
                    lock_path=_LOCK_PATH,
                    message=_format_lock_os_error(_LOCK_PATH, detail),
                    os_error=detail,
                )
                _thread_state.last_lock_error = err
                logger.warning("[ws-ckpt] %s", err.message)
                return False
        try:
            return fn()
        finally:
            if acquired:
                try:
                    os.rmdir(_LOCK_PATH)
                except OSError:
                    pass

    @staticmethod
    def sync(workspace: str, schedules: List[str]) -> bool:
        _thread_state.last_lock_error = None
        target = _cron_workspace(workspace)
        if target is None:
            return False

        def _do():
            # Fail closed: never touch the crontab when an interpolated
            # value could split a line or inject stdin via % (see _build_cron_line).
            if (
                "\n" in target
                or "\r" in target
                or any(not validate_cron_expr(s) for s in schedules)
            ):
                return False
            # A backslash before % cannot reach the job intact, so refuse to
            # install new lines for it; removal (empty schedules) still drops
            # entries the exact ownership match recognizes.
            if schedules and _CRON_UNSAFE_WORKSPACE_SEQ in target:
                return False
            binary = ""
            if schedules:
                executable = shutil.which("ws-ckpt")
                if executable is None:
                    return False
                # Save the discovered absolute command: cron has a restricted
                # PATH, and resolving a launcher symlink would pin an old release.
                binary = os.path.abspath(executable)
                if not _valid_cron_path(binary) or any(
                    character in binary for character in ("\n", "\r", "%")
                ):
                    return False
            lines = _read_crontab()
            if lines is None:
                return False
            kept = [l for l in lines if not _match_workspace(l, workspace, target)]
            for s in dedupe_cron_schedules(schedules):
                kept.append(_build_cron_line(target, s, binary))
            return _write_crontab(kept)
        return CrontabManager._with_lock(_do)

    @staticmethod
    def remove(workspace: str) -> bool:
        return CrontabManager.sync(workspace, [])

    @staticmethod
    def sync_with_retry(workspace: str, schedules: List[str], retries: int = 3) -> bool:
        _thread_state.last_lock_error = None
        for _ in range(retries):
            if CrontabManager.sync(workspace, schedules):
                return True
            if CrontabManager.last_lock_error() is not None:
                return False
        return False

    @staticmethod
    def remove_with_retry(workspace: str, retries: int = 3) -> bool:
        return CrontabManager.sync_with_retry(workspace, [], retries)

    @staticmethod
    def migrate(old_workspace: str, new_workspace: str, schedules: List[str]) -> List[str]:
        """Remove old crontab entries and install under new workspace. Returns warnings."""
        warnings: List[str] = []
        if old_workspace and old_workspace != new_workspace:
            CrontabManager.clear_last_lock_error()
            if not CrontabManager.remove_with_retry(old_workspace):
                lock_err = CrontabManager.last_lock_error()
                if lock_err is not None:
                    warnings.append(
                        f"WARNING: Failed to remove cron entries for old workspace {old_workspace}: "
                        f"{lock_err.message} {STALE_CRON_WARNING}"
                    )
                else:
                    warnings.append(
                        f"WARNING: Failed to remove cron entries for old workspace {old_workspace}. "
                        f"{STALE_CRON_WARNING} "
                        f"Run `crontab -e` to manually remove lines containing -w '{old_workspace}'."
                    )
        if schedules:
            CrontabManager.clear_last_lock_error()
            if not CrontabManager.sync_with_retry(new_workspace, schedules):
                lock_err = CrontabManager.last_lock_error()
                if lock_err is not None:
                    warnings.append(
                        f"WARNING: Failed to install cron entries for {new_workspace}: "
                        f"{lock_err.message}"
                    )
                else:
                    warnings.append(
                        f"WARNING: Failed to install cron entries for {new_workspace}. "
                        f"Cron snapshots will not run until next session start or manual retry."
                    )
        return warnings

    @staticmethod
    def list_installed(workspace: str) -> List[str]:
        target = _cron_workspace(workspace)
        if target is None:
            return []
        lines = _read_crontab()
        if lines is None:
            return []
        result: List[str] = []
        for line in lines:
            if not _match_workspace(line, workspace, target):
                continue
            parts = line.split()
            if len(parts) >= 5:
                result.append(" ".join(parts[:5]))
        return result
