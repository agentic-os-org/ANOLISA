#!/usr/bin/env python3
"""Check whether a QwenPaw heartbeat configuration will actually run (exit 0/1)."""

import argparse
import json
import os
import re
import sys
from calendar import monthrange
from datetime import datetime, time, timedelta, timezone

MAX_TIMEOUT_SECONDS = 3600
TARGETS = ("main", "last", "inbox")
EVERY_RE = re.compile(r"^(?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?(?:(?P<seconds>\d+)s)?$", re.IGNORECASE)
CRON_FIELD_RE = re.compile(r"^[\d*\-/,]+$")
DOW_NAMED = r"(?:mon|tue|wed|thu|fri|sat|sun)"
DOW_FIELD_RE = re.compile(r"^(?:[\d*\-/,]+|" + DOW_NAMED + r"(?:-" + DOW_NAMED + r")?(?:/[\d]+)?)$", re.IGNORECASE)
CRON_FIELD_RANGES = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12))
CRON_DOW_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TRUE_STRINGS = frozenset(("1", "on", "t", "true", "y", "yes"))
FALSE_STRINGS = frozenset(("0", "off", "f", "false", "n", "no"))
_UNREADABLE = object()
_OVERFLOW = object()


def _cron_field_values(field: str, low: int, high: int) -> set:
    """Return the selected values, or an empty set for an invalid field."""
    values = set()
    for part in field.split(","):
        base, slash, step = part.partition("/")
        start, end = low, high
        try:
            if base != "*":
                first, dash, last = base.partition("-")
                if not first.isdecimal() or (dash and not last.isdecimal()):
                    return set()
                start = int(first)
                if dash:
                    end = int(last)
                elif not slash:
                    end = start
                if not low <= start <= end <= high:
                    return set()
            # A bare start with a step (20/3) runs through the field maximum.
            stride = int(step) if slash else 1
            if slash and (not step.isdecimal() or not 1 <= stride <= end - start):
                return set()
            values.update(range(start, end + 1, stride))
        except ValueError:
            # Python can reject very long decimal strings during conversion.
            return set()
    return values


def _cron_dow_in_range(field: str) -> bool:
    def numeric_part(part: str) -> str:
        # QwenPaw converts single-digit crontab endpoints to names. APScheduler
        # orders them from Monday (0) to Sunday (6), so 6-0 becomes sat-sun.
        base, slash, step = part.partition("/")
        if slash and re.fullmatch(r"[0-7]", base) and step.isdecimal() and step.strip("0"):
            # QwenPaw turns a single weekday into a name (6 -> sat) before
            # scheduling, and named weekdays ignore the step suffix, so 6/2
            # runs like sat/2 while a zero step stays rejected.
            return "0"
        if re.fullmatch(r"[0-7]-[0-7]", base):
            base = "-".join(str((int(day) - 1) % 7) for day in base.split("-"))
        elif base == "7":
            # Keep the existing step checks for a standalone Sunday.
            base = "0"
        return base + slash + step

    lowered = ",".join(numeric_part(part) for part in field.lower().split(","))
    if lowered.startswith(CRON_DOW_NAMES):
        # Named weekdays use a different scheduler expression. Preserve the
        # existing positive-step check without applying numeric span rules.
        lowered, slash, step = lowered.partition("/")
        if slash:
            try:
                if int(step) < 1:
                    return False
            except ValueError:
                return False
    for index, name in enumerate(CRON_DOW_NAMES):
        lowered = lowered.replace(name, str(index))
    return bool(_cron_field_values(lowered, 0, 6))


def _parse_every(value):
    """Return (seconds, None) for a duration or (None, None) for cron."""
    if not isinstance(value, str):
        return None, "every must be a string"
    text = value.strip()
    if not text:
        return None, "every must not be empty"
    parts = text.split()
    if len(parts) == 5:
        if not all(CRON_FIELD_RE.match(p) for p in parts[:4]):
            return None, "every cron fields must use digits and * - , /"
        fields = {}
        for field, (name, low, high) in zip(parts[:4], CRON_FIELD_RANGES):
            fields[name] = _cron_field_values(field, low, high)
            if not fields[name]:
                return None, "every cron %s field is out of range: %s" % (name, field)
        if not DOW_FIELD_RE.match(parts[4]):
            return None, "every cron day-of-week field is invalid"
        if not _cron_dow_in_range(parts[4]):
            return None, "every cron day-of-week field is out of range: %s" % parts[4]
        # Cron has no year field. A leap year includes every possible date.
        if min(fields["day"]) > max(monthrange(2000, month)[1] for month in fields["month"]):
            return None, "every cron day does not occur in any selected month"
        return None, None
    match = EVERY_RE.match(text)
    if not match or not any(match.groupdict().values()):
        return None, "every must be Nh/Nm/Ns (for example 1h30m) or a 5-field cron"
    try:
        total = sum(int(match.group(k) or 0) * m for k, m in (("hours", 3600), ("minutes", 60), ("seconds", 1)))
        if total > 0:
            datetime.now(timezone.utc) + timedelta(seconds=total)
    except (ValueError, OverflowError):
        return None, "every duration value is out of range"
    if total <= 0:
        return None, "every must be greater than zero"
    return total, None


def _coerce_bool(value):
    """Mirror the lax bool coercion QwenPaw's config model applies to enabled."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.lower()
        if text in TRUE_STRINGS:
            return True
        if text in FALSE_STRINGS:
            return False
    return None


def _coerce_timeout(value):
    """Mirror the lax int coercion QwenPaw's config model applies to timeoutSeconds."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        # Python int() accepts non-ASCII digits that the timeout model rejects.
        # Keep optional signs, digit separators and zero fractional parts.
        match = re.fullmatch(r"([+-]?[0-9_]+)(?:\.0+)?", value.strip())
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None
    return None


def _parse_active_time(value):
    """Return (hour, minute), _OVERFLOW on C-int overflow, or None."""
    try:
        parts = value.strip().split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        time(hour, minute)
    except OverflowError:
        return _OVERFLOW
    except (ValueError, IndexError, AttributeError):
        return None
    return hour, minute


def _validate_heartbeat(heartbeat):
    if not isinstance(heartbeat, dict):
        return ["heartbeat must be an object"], []
    problems = []
    warnings = []
    enabled = heartbeat.get("enabled", False)
    if _coerce_bool(enabled) is not True:
        problems.append("heartbeat.enabled is %r (default false); set it to true" % (enabled,))
    _seconds, error = _parse_every(heartbeat.get("every", "6h"))
    if error:
        problems.append("heartbeat.every: %s" % error)
    target = heartbeat.get("target", "main")
    if not isinstance(target, str):
        problems.append("heartbeat.target must be a string; got %r" % (target,))
    elif target.strip().lower() not in TARGETS:
        warnings.append("heartbeat.target is %r; QwenPaw only dispatches for last or inbox and falls back to main" % (target,))
    # HeartbeatConfig accepts field names, but an explicit alias wins even for null.
    timeout_key = "timeoutSeconds" if "timeoutSeconds" in heartbeat else "timeout_seconds"
    timeout = heartbeat.get(timeout_key, 300)
    seconds = _coerce_timeout(timeout)
    if seconds is None or not 1 <= seconds <= MAX_TIMEOUT_SECONDS:
        problems.append("heartbeat.%s must be an integer in 1..%d; got %r" % (
            timeout_key, MAX_TIMEOUT_SECONDS, timeout,
        ))
    active_key = "activeHours" if "activeHours" in heartbeat else "active_hours"
    active = heartbeat.get(active_key)
    if active is not None:
        if not isinstance(active, dict):
            problems.append("heartbeat.%s must be an object or null" % active_key)
        else:
            for key, default in (("start", "08:00"), ("end", "22:00")):
                value = active.get(key, default)
                path = "heartbeat.%s.%s" % (active_key, key)
                if not isinstance(value, str):
                    problems.append("%s must be a string; got %r" % (path, value))
                else:
                    parsed = _parse_active_time(value)
                    if parsed is _OVERFLOW:
                        problems.append("%s overflows time range; got %r" % (path, value))
                    elif parsed is None:
                        warnings.append(
                            "%s is %r; QwenPaw cannot parse it and ignores the active-hours window" % (path, value)
                        )
    return problems, warnings


def _decode_heartbeat_markdown(raw):
    """Mirror QwenPaw read_text_file_with_encoding_fallback decoding ladder."""
    for encoding in ("utf-8-sig", "utf-8", "gbk", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue


def _read_json(path, problems):
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except (OSError, ValueError, RecursionError) as exc:
        problems.append("cannot read %s: %s" % (path, exc))
        return _UNREADABLE


def _is_single_path_component(value):
    """Return True when value is one safe directory or file name."""
    if not isinstance(value, str) or not value or value in (".", ".."):
        return False
    if "/" in value or "\\" in value or "\x00" in value:
        return False
    if os.path.isabs(value) or os.path.splitdrive(value)[0]:
        return False
    return True


def _validate_workspace_inputs(agent_id, filename):
    """Return problems for unsafe agent ids or heartbeat filenames."""
    problems = []
    if not _is_single_path_component(agent_id):
        problems.append(
            "--agent-id must be a single directory name under workspaces/; got %r"
            % (agent_id,)
        )
    if not _is_single_path_component(filename):
        problems.append(
            "QWENPAW_HEARTBEAT_FILE must be a single filename inside the agent workspace; got %r"
            % (filename,)
        )
    return problems


def _has_control_chars(value):
    return any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f for ch in value)


def _valid_home(value):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not _has_control_chars(value)
        and os.path.isabs(value)
    )


def _has_available_home(raw):
    """Return True when the home directory named by a leading '~' is usable."""
    is_current = raw == "~" or raw[1:2] in (("/", "\\") if os.name == "nt" else ("/",))
    if os.name == "nt":
        if not is_current:
            return False
        if "USERPROFILE" in os.environ:
            return _valid_home(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if _has_control_chars(drive):
                return False
            return _valid_home(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home(os.environ.get("HOME", ""))
    if is_current and "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        import pwd
    except ImportError:
        return False
    try:
        if is_current:
            getuid, getpwuid = getattr(os, "getuid", None), getattr(pwd, "getpwuid", None)
            return callable(getuid) and callable(getpwuid) and _valid_home(getpwuid(getuid()).pw_dir)
        username = raw[1:].partition("/")[0]
        getpwnam = getattr(pwd, "getpwnam", None)
        return callable(getpwnam) and _valid_home(getpwnam(username).pw_dir)
    except (KeyError, AttributeError, OSError, UnicodeError):
        return False


def _expand_home_path(value, label):
    """Expand a literal leading '~' only against a usable home directory."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s must be a non-empty path" % label)
    if _has_control_chars(value):
        raise ValueError("%s must not contain control characters" % label)
    if not value.startswith("~"):
        return value
    is_current = value == "~" or value[1:2] in (("/", "\\") if os.name == "nt" else ("/",))
    if not is_current and (os.name == "nt" or value.startswith("~\\")):
        return value
    unavailable = (
        "cannot expand home directory in %s: home directory is unavailable or blank"
        % label
    )
    if not _has_available_home(value):
        raise ValueError(unavailable)
    try:
        expanded = os.path.expanduser(value)
    except (RuntimeError, OSError):
        raise ValueError(unavailable) from None
    if expanded.startswith("~") and os.name == "nt" and is_current:
        home = os.environ.get("HOME", "")
        if _valid_home(home):
            suffix = value[2:].lstrip("/\\") if len(value) > 1 else ""
            expanded = os.path.join(home, suffix) if suffix else home
    if not expanded or expanded.startswith("~") or not os.path.isabs(expanded) or _has_control_chars(expanded):
        raise ValueError(unavailable)
    return expanded


def _workspace_paths(root, agent_id, filename, agents=None):
    """Use the profile workspace when QwenPaw has a profile mapping."""
    if isinstance(agents, dict) and "profiles" in agents:
        profiles = agents["profiles"]
        if not isinstance(profiles, dict) or agent_id not in profiles:
            raise ValueError("agent %r not found in config.json agents.profiles" % agent_id)
        profile = profiles[agent_id]
        path = profile.get("workspace_dir") if isinstance(profile, dict) else None
        if not isinstance(path, str) or not path.strip() or _has_control_chars(path):
            raise ValueError("invalid workspace_dir for agent %r" % agent_id)
        workspace = _expand_home_path(path, "workspace_dir for agent %r" % agent_id)
    else:
        workspace = os.path.join(root, "workspaces", agent_id)
    return (
        workspace,
        os.path.join(workspace, filename),
        os.path.join(workspace, "agent.json"),
    )


def check_heartbeat(working_dir, agent_id, environ=None):
    """Return (problems, info) for one agent's heartbeat configuration."""
    env = os.environ if environ is None else environ
    filename = env.get("QWENPAW_HEARTBEAT_FILE", "HEARTBEAT.md")
    warnings = []
    problems = _validate_workspace_inputs(agent_id, filename)
    info = {
        "workspace": None,
        "heartbeat_file": None,
        "agent_json": None,
        "heartbeat": None,
        "warnings": warnings,
    }
    if problems:
        return problems, info
    try:
        root = _expand_home_path(working_dir, "working directory")
    except (ValueError, RuntimeError) as exc:
        return [str(exc)], info

    config = os.path.join(root, "config.json")
    data = _read_json(config, []) if os.path.isfile(config) else None
    agents = data.get("agents") if isinstance(data, dict) else None
    defaults = agents.get("defaults") if isinstance(agents, dict) else None
    if isinstance(defaults, dict) and defaults.get("heartbeat") is not None:
        info["legacy_heartbeat"] = True

    try:
        workspace, heartbeat_file, agent_json = _workspace_paths(root, agent_id, filename, agents)
    except (ValueError, RuntimeError) as exc:
        return [str(exc)], info
    info.update(workspace=workspace, heartbeat_file=heartbeat_file, agent_json=agent_json)
    if not os.path.isfile(heartbeat_file):
        problems.append("%s not found; QwenPaw reads it from the agent workspace" % heartbeat_file)
    else:
        try:
            with open(heartbeat_file, "rb") as handle:
                raw = handle.read()
            if not _decode_heartbeat_markdown(raw).strip():
                problems.append("%s is empty; heartbeat is skipped" % heartbeat_file)
        except OSError as exc:
            problems.append("cannot read %s: %s" % (heartbeat_file, exc))
    if not os.path.isfile(agent_json):
        problems.append("%s not found" % agent_json)
    else:
        data = _read_json(agent_json, problems)
        if data is not _UNREADABLE:
            if isinstance(data, dict):
                heartbeat = data.get("heartbeat")
                info["heartbeat"] = heartbeat
                if heartbeat is None:
                    problems.append("%s has no heartbeat config" % agent_json)
                else:
                    heartbeat_problems, heartbeat_warnings = _validate_heartbeat(heartbeat)
                    problems.extend(heartbeat_problems)
                    warnings.extend(heartbeat_warnings)
            else:
                problems.append("%s must contain a JSON object" % agent_json)
    return problems, info


def _default_working_dir():
    """Match QwenPaw's runtime choice when the caller does not select a root."""
    configured = os.environ.get("QWENPAW_WORKING_DIR")
    if configured:
        return os.path.realpath(_expand_home_path(configured, "QWENPAW_WORKING_DIR"))
    legacy = _expand_home_path("~/.copaw", "default working directory")
    if os.path.exists(legacy):
        return os.path.realpath(legacy)
    return os.path.realpath(_expand_home_path("~/.qwenpaw", "default working directory"))


def _silence_stdout():
    """Point stdout at devnull so the shutdown flush cannot raise again."""
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            if devnull != target:
                os.dup2(devnull, target)
        finally:
            if devnull != target:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass


def _report_stdout_failure(error):
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write heartbeat report: %s\n" % error)
    _silence_stdout()
    return 1


def _write_report(lines):
    """Write the report, turning a closed stdout into a reported failure."""
    try:
        print("\n".join(lines), flush=True)
    except OSError as exc:
        _report_stdout_failure(exc)
        return False
    return True


def _run_cli(argv=None):
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        code = main(argv)
    except BrokenPipeError as exc:
        return _report_stdout_failure(exc)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            raise
        code = 0
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as exc:
            return _report_stdout_failure(exc)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check whether a QwenPaw heartbeat configuration will run.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--working-dir",
        help="Override QWENPAW_WORKING_DIR, an existing ~/.copaw, or the default ~/.qwenpaw.",
    )
    parser.add_argument("--agent-id", default="default")
    args = parser.parse_args(argv)
    if args.working_dir is not None:
        problems, info = check_heartbeat(args.working_dir, args.agent_id)
    else:
        try:
            working_dir = _default_working_dir()
        except (ValueError, RuntimeError) as exc:
            problems = [str(exc)]
            info = {
                "workspace": None,
                "heartbeat_file": None,
                "agent_json": None,
                "heartbeat": None,
                "warnings": [],
            }
        else:
            problems, info = check_heartbeat(working_dir, args.agent_id)
    lines = [
        "Agent: %s" % args.agent_id,
        "Workspace: %s" % info["workspace"],
        "HEARTBEAT.md: %s" % info["heartbeat_file"],
    ]
    if info.get("legacy_heartbeat"):
        lines.append(
            "Note: config.json agents.defaults.heartbeat is legacy; configure agent.json directly."
        )
    if problems:
        lines.append("Heartbeat will NOT run:")
        lines.extend("- %s" % problem for problem in problems)
        _write_report(lines)
        return 1
    if info["warnings"]:
        lines.append("Warnings:")
        lines.extend("- %s" % warning for warning in info["warnings"])
    lines.append("Heartbeat is enabled and the configuration is valid.")
    if not _write_report(lines):
        return 1
    return 0


if __name__ == "__main__":
    # Keep the configured encoding. A path that cannot be printed must not
    # turn a healthy heartbeat into a failed check or hide the diagnosis.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(_run_cli())
