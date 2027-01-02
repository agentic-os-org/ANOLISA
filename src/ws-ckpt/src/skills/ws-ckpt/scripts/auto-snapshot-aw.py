#!/usr/bin/env python3
"""Manage the workspace binding and snapshot switch for the current AW target."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn, TypeGuard

READ_TIMEOUT_SECONDS = 3
WRITE_TIMEOUT_SECONDS = 5
MAX_JSON_DEPTH = 128


class RejectedWrite(RuntimeError):
    """The Provider rejected the precondition before updating policy."""


def run(*command: str, timeout: float = READ_TIMEOUT_SECONDS) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        executable = Path(command[0]).name
        raise RuntimeError(f"{executable} timed out after {timeout:g}s") from error
    if result.returncode:
        message = (
            result.stderr.strip() or f"{command[-1]} exited with {result.returncode}"
        )
        if result.returncode == 2:
            raise RejectedWrite(message)
        raise RuntimeError(message)
    return result.stdout


def _reject_constant(value: str) -> NoReturn:
    raise RuntimeError(f"Non-finite JSON number: {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        _reject_constant(value)
    return number


def _load_json(raw: str) -> Any:
    try:
        data = json.loads(
            raw.removeprefix("\ufeff"),
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (RecursionError, ValueError) as error:
        raise RuntimeError("Invalid or excessively nested JSON response") from error
    # Decoder recursion limits vary by Python version. Count containers explicitly.
    pending = [(data, 1)]
    while pending:
        item, depth = pending.pop()
        if not isinstance(item, (dict, list)):
            continue
        if depth > MAX_JSON_DEPTH:
            raise RuntimeError("Excessively nested JSON response")
        children = item.values() if isinstance(item, dict) else item
        pending.extend(
            (child, depth + 1) for child in children if isinstance(child, (dict, list))
        )
    return data


def _dump_json(value: object, *, ensure_ascii: bool = False) -> str:
    try:
        return json.dumps(value, allow_nan=False, ensure_ascii=ensure_ascii)
    except (RecursionError, ValueError) as error:
        raise RuntimeError("Invalid or excessively nested JSON output") from error


def _valid_text(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not re.search(r"[\x00-\x1f\x7f-\x9f]", value)
    )


def _valid_workspace(value: object) -> bool:
    return _valid_text(value) and Path(value).is_absolute()


def status(provider: str) -> dict[str, Any]:
    data = _load_json(run(provider, "policy", "status"))
    if (
        not isinstance(data, dict)
        or not _valid_workspace(data.get("workspace"))
        or not _valid_text(data.get("target"))
        or not isinstance(data.get("enabled"), bool)
    ):
        raise RuntimeError("AW Provider returned an invalid snapshot status")
    submission = data.get("last_submission")
    if isinstance(submission, dict):
        started = submission.get("started_at_unix_ns")
        if type(started) is int and 0 <= started < 2**64:
            submission["started_at"] = datetime.fromtimestamp(
                started // 10**9,
                UTC,
            ).isoformat()
    return data


def binding(data: dict[str, Any]) -> tuple[str, str]:
    return data["workspace"], data["target"]


def workspace_registration(workspace: str) -> dict[str, Any] | None:
    try:
        raw = run("ws-ckpt", "status", "--workspace", workspace, "--format", "json")
    except RuntimeError as error:
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(error))
        if message.startswith("Error [WorkspaceNotFound]:"):
            return None
        raise
    report = _load_json(raw)
    workspaces = report.get("workspaces") if isinstance(report, dict) else None
    if (
        isinstance(workspaces, list)
        and len(workspaces) == 1
        and isinstance(workspaces[0], dict)
    ):
        entry = workspaces[0]
        ws_id = entry.get("ws_id")
        path = entry.get("path")
        if _valid_text(ws_id) and _valid_workspace(path):
            return entry
    raise RuntimeError(
        f"ws-ckpt returned an invalid workspace status for {workspace!r}"
    )


def check_workspace(workspace: str, requested: str | None) -> None:
    if requested is None or requested == workspace:
        return
    bound = workspace_registration(workspace)
    selected = workspace_registration(requested)
    if bound is None or selected is None or bound["ws_id"] != selected["ws_id"]:
        raise RuntimeError(
            f"Requested workspace does not match AW binding {workspace!r}"
        )


def confirmed_workspace(workspace: str) -> dict[str, Any]:
    entry = workspace_registration(workspace)
    if entry is None:
        raise RuntimeError(
            f"Workspace {workspace!r} is not registered; run ws-ckpt init before enabling"
        )
    path = Path(entry["path"])
    try:
        # Confirm the destination, but send the link's own identity to the provider.
        link = path.lstat()
        if not stat.S_ISLNK(link.st_mode) or not stat.S_ISDIR(path.stat().st_mode):
            raise RuntimeError(
                "Confirm a managed symlink to a workspace directory before enabling"
            )
    except OSError as error:
        raise RuntimeError(
            f"Cannot confirm managed workspace {path}: {error}"
        ) from error
    return {
        "ws_id": entry["ws_id"],
        "registered_path": entry["path"],
        "device": link.st_dev,
        "inode": link.st_ino,
        "change_time": divmod(link.st_ctime_ns, 10**9),
    }


def write_and_readback(
    provider: str,
    arguments: tuple[str, ...],
    expected_binding: tuple[str, str],
    *,
    expected_enabled: bool | None = None,
) -> dict[str, Any]:
    workspace, target = expected_binding
    write_error = None
    try:
        run(provider, *arguments, timeout=WRITE_TIMEOUT_SECONDS)
    except RejectedWrite:
        raise
    except (RuntimeError, OSError) as error:
        write_error = error

    try:
        after = status(provider)
    except (RuntimeError, ValueError, OSError) as error:
        failure = (
            f"write reported an error ({write_error})"
            if write_error
            else "write command succeeded"
        )
        raise RuntimeError(
            f"{failure}, but readback failed; current state is unknown: {error}"
        ) from error

    if binding(after) != (workspace, target):
        detail = f": {write_error}" if write_error else ""
        raise RuntimeError(
            f"AW binding differs from the requested binding; active workspace is {after['workspace']!r}{detail}"
        )
    if expected_enabled is not None and after["enabled"] != expected_enabled:
        actual = "enabled" if after["enabled"] else "disabled"
        detail = f": {write_error}" if write_error else ""
        raise RuntimeError(
            f"Snapshot switch did not reach the requested state; currently {actual}{detail}"
        )
    if write_error:
        after["persistence_confirmed"] = False
        after["write_error"] = str(write_error)
    return after


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "bind", "enable", "disable"))
    parser.add_argument("--workspace", help="Absolute workspace path to bind or match")
    parser.add_argument("--confirm-preview", help="Binding preview the user confirmed")
    args = parser.parse_args()
    if args.action == "bind" and args.workspace is None:
        parser.error("bind requires --workspace")
    if args.confirm_preview is not None and args.action != "bind":
        parser.error("--confirm-preview requires bind")

    try:
        if args.workspace is not None and not _valid_workspace(args.workspace):
            if _valid_text(args.workspace):
                parser.error("--workspace requires an absolute path")
            raise RuntimeError("Invalid --workspace")
        provider = os.environ["WS_CKPT_AW_PROVIDER"]
        if not _valid_text(provider):
            raise RuntimeError("Invalid WS_CKPT_AW_PROVIDER")
        target = os.environ.get("WS_CKPT_AW_TARGET", "")
        if (
            args.action == "bind" or "WS_CKPT_AW_TARGET" in os.environ
        ) and not _valid_text(target):
            raise RuntimeError("Invalid WS_CKPT_AW_TARGET")
        route_script = Path(__file__).absolute().with_name("auto-snapshot-route.sh")
        route = run("sh", str(route_script)).strip()
        if route != "aw_bound":
            raise RuntimeError(f"AW snapshot controls require aw_bound, got {route!r}")
        if args.action == "bind":
            command = ("bind", "--agent", target, "--workspace", args.workspace)
            confirmation = args.confirm_preview
            if confirmation is None:
                preview = json.loads(run(provider, *command, "--preview"))
                if preview["current_workspace"] not in (None, args.workspace):
                    print(json.dumps({"confirmation_required": True, "preview": preview}, ensure_ascii=False))
                    return 0
                confirmation = json.dumps(preview)
            result = write_and_readback(
                provider,
                (*command, "--confirm-preview", confirmation),
                (args.workspace, target),
            )
            print(_dump_json(result))
            return 0
        before = status(provider)
        workspace = before["workspace"]
        enabling = args.action == "enable"
        arguments: tuple[str, ...] = ("policy", args.action, "--workspace", workspace)
        if enabling:
            selected = confirmed_workspace(args.workspace or workspace)
            if args.workspace not in (
                None,
                workspace,
            ) and selected != confirmed_workspace(workspace):
                raise RuntimeError(
                    f"Requested workspace does not match AW binding {workspace!r}"
                )
            arguments += (
                "--expected-registration",
                _dump_json(selected, ensure_ascii=True),
            )
        else:
            check_workspace(workspace, args.workspace)
        if args.action == "status":
            print(_dump_json(before))
            return 0

        result = write_and_readback(
            provider,
            arguments,
            binding(before),
            expected_enabled=enabling,
        )
        print(_dump_json(result))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        print(f"AW snapshot control failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
