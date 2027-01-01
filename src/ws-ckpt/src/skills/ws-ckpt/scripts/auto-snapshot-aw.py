#!/usr/bin/env python3
"""Manage the workspace binding and snapshot switch for the current AW target."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


READ_TIMEOUT_SECONDS = 3
WRITE_TIMEOUT_SECONDS = 5


class RejectedWrite(RuntimeError):
    """The Provider rejected the precondition before updating policy."""


def run(*command: str, timeout: float = READ_TIMEOUT_SECONDS) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        executable = Path(command[0]).name
        raise RuntimeError(f"{executable} timed out after {timeout:g}s") from error
    if result.returncode:
        error = result.stderr.strip() or f"{command[-1]} exited with {result.returncode}"
        if result.returncode == 2:
            raise RejectedWrite(error)
        raise RuntimeError(error)
    return result.stdout


def status(provider):
    data = json.loads(run(provider, "policy", "status"))
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("workspace"), str)
        or not Path(data["workspace"]).is_absolute()
        or not isinstance(data.get("target"), str)
        or not data["target"]
        or not isinstance(data.get("enabled"), bool)
    ):
        raise RuntimeError("AW Provider returned an invalid snapshot status")
    submission = data.get("last_submission")
    if isinstance(submission, dict):
        started = submission.get("started_at_unix_ns")
        if type(started) is int and 0 <= started < 2**64:
            submission["started_at"] = datetime.fromtimestamp(
                started // 10**9, timezone.utc,
            ).isoformat()
    return data


def binding(data):
    return data["workspace"], data["target"]


def workspace_registration(workspace):
    try:
        report = json.loads(run("ws-ckpt", "status", "--workspace", workspace, "--format", "json"))
    except RuntimeError as error:
        if str(error).removeprefix("\x1b[31m").startswith("Error [WorkspaceNotFound]:"):
            return None
        raise
    workspaces = report.get("workspaces") if isinstance(report, dict) else None
    if isinstance(workspaces, list) and len(workspaces) == 1 and isinstance(workspaces[0], dict):
        entry = workspaces[0]
        ws_id = entry.get("ws_id")
        path = entry.get("path")
        if isinstance(ws_id, str) and ws_id and isinstance(path, str) and Path(path).is_absolute():
            return entry
    raise RuntimeError(f"ws-ckpt returned an invalid workspace status for {workspace!r}")


def check_workspace(workspace, requested):
    if requested is None or requested == workspace:
        return
    bound = workspace_registration(workspace)
    selected = workspace_registration(requested)
    if bound is None or selected is None or bound["ws_id"] != selected["ws_id"]:
        raise RuntimeError(f"Requested workspace does not match AW binding {workspace!r}")


def confirmed_workspace(workspace):
    entry = workspace_registration(workspace)
    if entry is None:
        raise RuntimeError(f"Workspace {workspace!r} is not registered; run ws-ckpt init before enabling")
    link = Path(entry["path"]).lstat()
    if not stat.S_ISLNK(link.st_mode):
        raise RuntimeError("Confirm a registered workspace with a managed symlink before enabling")
    return {
        "ws_id": entry["ws_id"],
        "registered_path": entry["path"],
        "device": link.st_dev,
        "inode": link.st_ino,
        "change_time": divmod(link.st_ctime_ns, 10**9),
    }


def write_and_readback(provider, arguments, expected_binding, *, expected_enabled=None):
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
        failure = f"write reported an error ({write_error})" if write_error else "write command succeeded"
        raise RuntimeError(f"{failure}, but readback failed; current state is unknown: {error}") from error

    if binding(after) != (workspace, target):
        detail = f": {write_error}" if write_error else ""
        raise RuntimeError(
            f"AW binding differs from the requested binding; active workspace is {after['workspace']!r}{detail}"
        )
    if expected_enabled is not None and after["enabled"] != expected_enabled:
        actual = "enabled" if after["enabled"] else "disabled"
        detail = f": {write_error}" if write_error else ""
        raise RuntimeError(f"Snapshot switch did not reach the requested state; currently {actual}{detail}")
    if write_error:
        after["persistence_confirmed"] = False
        after["write_error"] = str(write_error)
    return after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "bind", "enable", "disable"))
    parser.add_argument("--workspace", help="Absolute workspace path to bind or match")
    parser.add_argument("--confirm-preview", help="Binding preview the user confirmed")
    args = parser.parse_args()
    if args.action == "bind" and args.workspace is None:
        parser.error("bind requires --workspace")
    if args.workspace is not None and not Path(args.workspace).is_absolute():
        parser.error("--workspace requires an absolute path")
    if args.confirm_preview is not None and args.action != "bind":
        parser.error("--confirm-preview requires bind")

    try:
        route_script = Path(__file__).absolute().with_name("auto-snapshot-route.sh")
        route = run("sh", str(route_script)).strip()
        if route != "aw_bound":
            raise RuntimeError(f"AW snapshot controls require aw_bound, got {route!r}")
        provider = os.environ["WS_CKPT_AW_PROVIDER"]
        if args.action == "bind":
            target = os.environ["WS_CKPT_AW_TARGET"]
            command = ("bind", "--agent", target, "--workspace", args.workspace)
            confirmation = args.confirm_preview
            if confirmation is None:
                preview = json.loads(run(provider, *command, "--preview"))
                if not isinstance(preview, dict) or "current_workspace" not in preview:
                    raise RuntimeError("AW Provider returned an invalid bind preview")
                if preview["current_workspace"] not in (None, args.workspace):
                    print(json.dumps({"confirmation_required": True, "preview": preview}, ensure_ascii=False))
                    return 0
                confirmation = json.dumps(preview)
            result = write_and_readback(
                provider,
                (*command, "--confirm-preview", confirmation),
                (args.workspace, target),
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        before = status(provider)
        workspace = before["workspace"]
        enabling = args.action == "enable"
        arguments = ("policy", args.action, "--workspace", workspace)
        if enabling:
            selected = confirmed_workspace(args.workspace or workspace)
            if args.workspace not in (None, workspace) and selected != confirmed_workspace(workspace):
                raise RuntimeError(f"Requested workspace does not match AW binding {workspace!r}")
            arguments += ("--expected-registration", json.dumps(selected))
        else:
            check_workspace(workspace, args.workspace)
        if args.action == "status":
            print(json.dumps(before, ensure_ascii=False))
            return 0

        result = write_and_readback(
            provider,
            arguments,
            binding(before),
            expected_enabled=enabling,
        )
        print(json.dumps(result, ensure_ascii=False))
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        print(f"AW snapshot control failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
