#!/usr/bin/env python3
"""Check whether a QwenPaw heartbeat configuration will actually run (exit 0/1)."""

import argparse
import json
import os
import re
import sys
import unicodedata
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


def _cron_field_in_range(field, low, high):
    """Return True when every value, range and step in a cron field fits low..high."""
    for part in field.split(","):
        base, _, step = part.partition("/")
        if step and (not step.isdigit() or int(step) < 1):
            return False
        if base == "*":
            continue
        if "-" in base:
            start, _, end = base.partition("-")
            if not (start.isdigit() and end.isdigit()):
                return False
            if not low <= int(start) <= int(end) <= high:
                return False
        elif base.isdigit():
            if not low <= int(base) <= high:
                return False
        else:
            return False
    return True


def _cron_dow_in_range(field):
    lowered = field.lower()
    for index, name in enumerate(CRON_DOW_NAMES):
        lowered = lowered.replace(name, str(index))
    return _cron_field_in_range(lowered, 0, 6)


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
        for field, (name, low, high) in zip(parts[:4], CRON_FIELD_RANGES):
            if not _cron_field_in_range(field, low, high):
                return None, "every cron %s field is out of range: %s" % (name, field)
        if not DOW_FIELD_RE.match(parts[4]):
            return None, "every cron day-of-week field is invalid"
        if not _cron_dow_in_range(parts[4]):
            return None, "every cron day-of-week field is out of range: %s" % parts[4]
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
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            pass
        if re.match(r"^[+-]?[\d_]+\.[0]+$", text):
            try:
                return int(text.split(".", 1)[0])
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
    timeout = heartbeat.get("timeoutSeconds", 300)
    seconds = _coerce_timeout(timeout)
    if seconds is None or not 1 <= seconds <= MAX_TIMEOUT_SECONDS:
        problems.append("heartbeat.timeoutSeconds must be an integer in 1..%d; got %r" % (MAX_TIMEOUT_SECONDS, timeout))
    active = heartbeat.get("activeHours")
    if active is not None:
        if not isinstance(active, dict):
            problems.append("heartbeat.activeHours must be an object or null")
        else:
            for key, default in (("start", "08:00"), ("end", "22:00")):
                value = active.get(key, default)
                if not isinstance(value, str):
                    problems.append("heartbeat.activeHours.%s must be a string; got %r" % (key, value))
                else:
                    parsed = _parse_active_time(value)
                    if parsed is _OVERFLOW:
                        problems.append("heartbeat.activeHours.%s overflows time range; got %r" % (key, value))
                    elif parsed is None:
                        warnings.append("heartbeat.activeHours.%s is %r; QwenPaw cannot parse it and ignores the active-hours window" % (key, value))
    return problems, warnings


def _decode_heartbeat_markdown(raw):
    """Mirror QwenPaw read_text_file_with_encoding_fallback decoding ladder."""
    for encoding in ("utf-8-sig", "utf-8", "gbk", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue


def _has_control_chars(value):
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _unique_json_pairs(pairs):
    seen = {}
    for key, val in pairs:
        if key in seen:
            raise ValueError("duplicate key %r" % (key,))
        seen[key] = val
    return seen


def _reject_non_finite(token):
    raise ValueError("non-finite JSON constant %r" % (token,))


def _read_json(path, problems, *, strict=True):
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            if strict:
                return json.load(
                    handle,
                    object_pairs_hook=_unique_json_pairs,
                    parse_constant=_reject_non_finite,
                )
            return json.load(handle)
    except (OSError, ValueError, RecursionError) as exc:
        problems.append("cannot read %s: %s" % (path, exc))
        return _UNREADABLE


def _validate_working_dir(working_dir):
    if not isinstance(working_dir, str) or not working_dir.strip():
        return None, "working_dir must be a non-empty path"
    if _has_control_chars(working_dir):
        return None, "working_dir must not contain control characters"
    if working_dir.startswith("~"):
        expanded = os.path.expanduser(working_dir)
        if expanded.startswith("~") or _has_control_chars(expanded):
            return None, "cannot expand home directory in working_dir: %r" % (working_dir,)
        return expanded, None
    return working_dir, None


def _validate_agent_id(agent_id):
    if not isinstance(agent_id, str) or not agent_id.strip():
        return "agent_id must be a non-empty string"
    if _has_control_chars(agent_id):
        return "agent_id must not contain control characters"
    seps = tuple(sep for sep in (os.sep, os.altsep, "/", "\\") if sep)
    if (
        agent_id in (".", "..")
        or os.path.isabs(agent_id)
        or os.path.splitdrive(agent_id)[0]
        or any(sep in agent_id for sep in seps)
    ):
        return "agent_id must be a single path component without separators; got %r" % (agent_id,)
    return None


def _resolve_heartbeat_file(workspace, filename):
    if not isinstance(filename, str) or not filename.strip():
        return None, "QWENPAW_HEARTBEAT_FILE must be a non-empty relative path"
    if _has_control_chars(filename):
        return None, "QWENPAW_HEARTBEAT_FILE must not contain control characters"
    if os.path.isabs(filename) or os.path.splitdrive(filename)[0]:
        return None, "QWENPAW_HEARTBEAT_FILE must be relative to the agent workspace; got %r" % (filename,)
    norm = os.path.normpath(filename)
    if norm in (".", "..") or norm.startswith(".." + os.sep):
        return None, "QWENPAW_HEARTBEAT_FILE must stay inside the agent workspace; got %r" % (filename,)
    ws_abs = os.path.abspath(workspace)
    candidate = os.path.join(workspace, norm)
    cand_abs = os.path.abspath(candidate)
    if os.path.commonpath([ws_abs, cand_abs]) != ws_abs or cand_abs == ws_abs:
        return None, "QWENPAW_HEARTBEAT_FILE must stay inside the agent workspace; got %r" % (filename,)
    return candidate, None


def check_heartbeat(working_dir, agent_id, environ=None):
    """Return (problems, info) for one agent's heartbeat configuration."""
    env = os.environ if environ is None else environ
    filename = env.get("QWENPAW_HEARTBEAT_FILE", "HEARTBEAT.md")
    problems = []
    warnings = []

    root, root_err = _validate_working_dir(working_dir)
    agent_err = _validate_agent_id(agent_id)
    if root_err:
        problems.append(root_err)
    if agent_err:
        problems.append(agent_err)
    if root_err or agent_err:
        info = {
            "workspace": "",
            "heartbeat_file": "",
            "agent_json": "",
            "heartbeat": None,
            "warnings": warnings,
        }
        return problems, info

    workspace = os.path.join(root, "workspaces", agent_id)
    heartbeat_file, hb_err = _resolve_heartbeat_file(workspace, filename)
    agent_json = os.path.join(workspace, "agent.json")
    info = {
        "workspace": workspace,
        "heartbeat_file": heartbeat_file or "",
        "agent_json": agent_json,
        "heartbeat": None,
        "warnings": warnings,
    }
    if hb_err:
        problems.append(hb_err)
    elif os.path.isdir(heartbeat_file):
        problems.append("%s is a directory, expected a regular file" % heartbeat_file)
    elif not os.path.isfile(heartbeat_file):
        problems.append("%s not found; QwenPaw reads it from the agent workspace" % heartbeat_file)
    else:
        try:
            with open(heartbeat_file, "rb") as handle:
                raw = handle.read()
            if not _decode_heartbeat_markdown(raw).strip():
                problems.append("%s is empty; heartbeat is skipped" % heartbeat_file)
        except OSError as exc:
            problems.append("cannot read %s: %s" % (heartbeat_file, exc))
    if os.path.isdir(agent_json):
        problems.append("%s is a directory, expected a JSON file" % agent_json)
    elif not os.path.isfile(agent_json):
        problems.append("%s not found" % agent_json)
    else:
        data = _read_json(agent_json, problems, strict=True)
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
    legacy = os.path.join(root, "config.json")
    if os.path.isfile(legacy):
        data = _read_json(legacy, [], strict=False)
        agents = data.get("agents") if isinstance(data, dict) else None
        defaults = agents.get("defaults") if isinstance(agents, dict) else None
        if isinstance(defaults, dict) and defaults.get("heartbeat") is not None:
            info["legacy_heartbeat"] = True
    return problems, info


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check whether a QwenPaw heartbeat configuration will run.")
    parser.add_argument("--working-dir", default=os.path.join("~", ".qwenpaw"))
    parser.add_argument("--agent-id", default="default")
    args = parser.parse_args(argv)
    problems, info = check_heartbeat(args.working_dir, args.agent_id)
    print("Agent: %s\nWorkspace: %s\nHEARTBEAT.md: %s" % (args.agent_id, info["workspace"], info["heartbeat_file"]))
    if info.get("legacy_heartbeat"):
        print("Note: config.json agents.defaults.heartbeat is legacy; configure agent.json directly.")
    if problems:
        print("Heartbeat will NOT run:")
        print("\n".join("- %s" % p for p in problems))
        return 1
    if info["warnings"]:
        print("Warnings:")
        print("\n".join("- %s" % w for w in info["warnings"]))
    print("Heartbeat is enabled and the configuration is valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
